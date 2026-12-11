"""Guardian configuration — BOTH SIDES. YAML loader with env var overrides."""

from __future__ import annotations

import dataclasses
import logging
import math
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

#: ``swap_ceiling_pct`` value that removes a swap ceiling (see GuardianConfig).
SWAP_CEILING_OFF = "off"

_DEFAULT_CONFIG_PATH = (
    Path(__file__).resolve().parent.parent.parent.parent / "config" / "guardian.yaml"
)


@dataclass
class ProbeConfig:
    """Timeouts and thresholds for individual health probes."""

    probe_timeout_s: int = 10
    ping_count: int = 1
    ping_timeout_s: int = 3
    http_timeout_s: int = 10
    journal_lines: int = 1


@dataclass
class SuspiciousChecksConfig:
    """Thresholds for 'healthy but suspicious' checks."""

    memory_warning_pct: float = 85.0
    tmp_warning_pct: float = 70.0
    tick_max_gap_s: int = 600
    tick_min_interval_s: int = 120
    tick_history_count: int = 10
    error_spike_window_min: int = 30
    error_spike_threshold: int = 50
    db_latency_warning_ms: float = 5000.0  # Normal is <100ms; 5s = serious degradation
    io_pressure_threshold_pct: float = 10.0  # PSI full avg10 above this → warning


@dataclass
class ConfirmationConfig:
    """State machine confirmation protocol settings."""

    recheck_delay_s: int = 30
    max_recheck_attempts: int = 3
    required_failed_signals: int = 2
    bootstrap_grace_s: int = 300
    # A failure episode that starts within this long after a detected host
    # reboot gets this grace instead: a cold boot of the container stack is
    # slow. MEASURED on a live install: Genesis was healthy again by itself
    # about 13.5 min after the first failed probe, while the 300 s grace had
    # already expired and paged "Genesis down — all automated recovery failed".
    post_reboot_grace_s: int = 1200
    pause_reminder_hours: int = 24
    confirmed_dead_timeout_s: int = 600  # Auto-reset after 10min stuck
    max_auto_resets: int = 3  # Prevent infinite reset oscillation


@dataclass
class AlertConfig:
    """Alert channel configuration."""

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_thread_id: str = ""


@dataclass
class CCConfig:
    """Claude Code diagnosis engine settings.

    The Guardian's CC invocation is the highest-stakes CC call in the system.
    When it fires, Genesis is down. Use the best model available (opus) with
    generous limits — these are runaway guards, not operational constraints.
    """

    enabled: bool = True
    model: str = "opus"
    # Thinking effort for diagnosis: low/medium/high/xhigh/max. Omitted at
    # dispatch for models that don't use an effort setting (Haiku).
    effort: str = "high"
    timeout_s: int = 3600  # 60 min — must not clip downloads or deep investigation
    max_turns: int = 50    # Runaway guard — legitimate work is ~15-30 turns
    path: str = "claude"
    work_dir: str = "/var/lib/guardian-snapshots/cc-sessions"
    # Daily auth canary: one minimal real call through the diagnosis's own
    # credential path, so a recovery brain that cannot authenticate is found on
    # a quiet day instead of during an outage.
    canary_enabled: bool = True
    canary_interval_h: int = 24


@dataclass
class BriefingConfig:
    """Shared filesystem briefing settings.

    Genesis writes a curated briefing to the shared mount. Guardian reads
    it before CC diagnosis to give the investigator situational awareness.
    """

    enabled: bool = True
    # Relative to state_dir: {state_dir}/shared/briefing/guardian_briefing.md
    shared_subdir: str = "shared"
    briefing_filename: str = "guardian_briefing.md"
    max_age_s: int = 600  # 10 min — stale after this


@dataclass
class SnapshotConfig:
    """Incus snapshot management settings."""

    # Non-healthy snapshots kept by take()'s delete-before-create (the latest
    # healthy snapshot is exempt there and rotated by mark_healthy instead).
    # 2 so the healthy lifeline and the newest pre-recovery snapshot coexist.
    retention: int = 2
    prefix: str = "guardian-"
    take_pre_recovery: bool = True  # Take snapshot before recovery action
    # Daily 'healthy' snapshot while the guardian state is HEALTHY — produces
    # the offline SNAPSHOT_ROLLBACK lifeline (without it, rollback has no
    # target and always fails). Rotation is create-then-delete, so it keeps
    # exactly one healthy snapshot ONLY while creates succeed: a refused
    # create (the pool gate, or LVM's own threshold) leaves the old one in
    # place, still diverging. mark_healthy therefore rotates delete-first when
    # a MEASURED pool refusal meets a lifeline that is over a day old AND LVM
    # shows the snapshots hold space no live volume maps (LVM-thin only); a
    # pool full of live data keeps it. Set false to stop taking (existing healthy
    # snapshots then age out via expiry / pool relief).
    healthy_enabled: bool = True
    max_pool_usage_pct: float = 80.0  # Fallback threshold if headroom check unavailable
    min_headroom_gb: float = 5.0  # Minimum free space floor for headroom check
    # Age-based prune: delete non-healthy guardian snapshots older than this
    # many days, regardless of retention count. Healthy (rollback) snapshots are
    # never pruned — they are rotated after a successful create and freed by
    # pool relief under pressure, both via SnapshotManager.delete_healthy.
    # Backstops the incident where
    # stale guardian-pre-recovery snapshots accumulated CoW divergence for months.
    max_age_days: int = 14
    # incus `snapshots.expiry` — daemon-side auto-deletion after this interval
    # (units: s/m/h/d/w/M/y). A guardian-independent kill switch that fires even
    # if the guardian process is dead. Which snapshots it covers depends on the
    # Incus version: on Incus 6.0.0 it was measured stamping manually-created
    # snapshots too (a guardian snapshot carried expires_at = created + 2w);
    # newer releases split manual snapshots out to `snapshots.expiry.manual`,
    # which this deliberately does not set (instance-wide; it would expire
    # snapshots the user creates by hand). Empty string disables enforcement.
    expiry: str = "2w"
    # Maintenance window for ROUTINE deletions (deletion_window.py): the
    # superseded healthy snapshot after a rotation and prune's retention/age
    # deletions wait for it. Deleting a large btrfs subvolume can stall
    # filesystem commits for minutes under quota accounting. "HH:MM-HH:MM" (an
    # end before the start crosses midnight) or "any" (no window: delete when
    # due, the behaviour before the window existed). Invalid -> the default.
    # Pressure-driven deletions (pool relief, delete-first) never wait.
    deletion_window: str = "05:00-07:00"
    # IANA zone the window is read in. Empty -> genesis.env.user_timezone()
    # (genesis.yaml `timezone`, then USER_TIMEZONE, then UTC) on this host.
    deletion_window_timezone: str = ""


@dataclass
class RecoveryConfig:
    """Recovery engine settings."""

    verification_delay_s: int = 30
    max_escalations: int = 3
    max_io_triage_attempts: int = 5  # Separate budget for IO_TRIAGE (low-risk)
    # On a `live` checkout, an approved REVERT_CODE drops the newest candidate
    # through the deploy engine (#2978). Off, `live` behaves as it did before:
    # the proposal becomes RESTART_CONTAINER and no candidate is read.
    live_engine: bool = False

    def __post_init__(self) -> None:
        # _build_sub passes raw YAML, where a quoted "false" is truthy: only a
        # real bool arms the engine.
        if not isinstance(self.live_engine, bool):
            logger.warning(
                "recovery.live_engine is %r, not true or false: reading it as false",
                self.live_engine,
            )
            self.live_engine = False


@dataclass
class StoragePoolConfig:
    """Host storage-pool monitoring thresholds (LVM-thin data + metadata).

    The incident that motivated this: the LVM thin pool filled to 100% with no
    warning. Metadata exhaustion is worse than data exhaustion (it forces an
    offline thin_check/repair), so metadata alerts at LOWER percentages.
    """

    enabled: bool = True
    # Data-allocation tiers (percent of thin-pool data space used).
    data_warn_pct: float = 75.0
    data_high_pct: float = 85.0
    data_crit_pct: float = 92.0
    # Metadata tiers — alert earlier; metadata-full is nastier to recover.
    metadata_warn_pct: float = 60.0
    metadata_high_pct: float = 70.0
    metadata_crit_pct: float = 80.0
    # Backend-agnostic pool-used% tiers (incus space.used/total) — the FALLBACK
    # signal for non-LVM backends (btrfs), where data%/metadata% don't exist.
    # Only consulted when both LVM percents are absent (see pool.worst_tier).
    pool_used_warn_pct: float = 75.0
    pool_used_high_pct: float = 85.0
    pool_used_crit_pct: float = 92.0
    # Re-alert cadence while a tier is sustained (avoids per-tick spam but keeps
    # a live problem visible). Tier *increases* always alert immediately.
    realert_hours: float = 6.0
    # A tier is left only once the reading is this many points below its line,
    # so a pool that hovers at a line pages once, not on every crossing.
    exit_margin_pct: float = 5.0

    # --- Pressure RELIEF (pool_relief.py) -----------------------------------
    # The tiers above only ALERT. A thin pool once filled to 100% while CRITICAL
    # alerts fired every 6h for four days, because the space was held by a
    # guardian snapshot nothing was allowed to delete. Relief FREES guardian-
    # owned space (one snapshot per pass, the rollback lifeline last) when free
    # data or metadata space drops below its reserve.
    #   live       — delete guardian snapshots under the reserve
    #   alert_only — alert, never act
    #   off        — no relief (and no delete-first rotation)
    # Invalid values degrade to alert_only. Env kill switch:
    # GUARDIAN_POOL_RELIEF_DISABLED=1 forces alert_only.
    relief_mode: str = "live"
    # Data reserve, % of the pool: relief acts at or below this much free. Sized
    # to cover a backup-sized write burst (~2 GB) on a ~70 GB pool. A floor, not
    # the whole defence: delete-first rotation (snapshots.mark_healthy) stops
    # the snapshot-divergence fill long before the reserve is reached.
    min_reserve_pct: float = 3.0
    # Metadata reserve, % of the metadata LV. Higher than data's: metadata is
    # small (tens of MiB), a thin snapshot steps it up several points at once,
    # and a full metadata LV needs an offline repair. LVM's autoextend
    # (threshold 80%) grows metadata first when it can.
    min_meta_reserve_pct: float = 10.0

    # --- EARLY relief from the MEASURED growth rate (pool_runway.py) ---------
    # The reserve above is a floor. Relief also acts EARLY when the pool's
    # measured growth would fill data or metadata within early_horizon_hours.
    # Early relief has less authority than the reserve: it may delete
    # pre-recovery and superseded healthy snapshots, and the rollback lifeline
    # only once it is older than lifeline_max_age_hours (an old lifeline has
    # diverged the most) and, on LVM, measured holding space. A young lifeline
    # is only ever taken by the reserve rule. 0 disables early relief. An
    # invalid value in these keys disables early relief and the extend only.
    early_horizon_hours: float = 48.0
    lifeline_max_age_hours: float = 48.0
    # Pool history: one sample per interval, the newest max_samples kept
    # (2016 x 5 min = 7 days).
    history_sample_interval_s: int = 300
    history_max_samples: int = 2016
    # LVM partial extend (pool_extend.py; autoextend's own trigger, not the
    # rate): left unallocated in the VG (or twice the metadata LV, if larger)
    # so the metadata LV can still grow.
    extend_keep_free_mib: int = 512


@dataclass
class MemoryTiersConfig:
    """Host-side RAM monitoring thresholds (container cgroup + host-VM).

    Complements the container's own `infra:container_memory_high` alert, which
    dies exactly when the container thrashes/OOMs. The guardian — outside the
    blast radius — pages out-of-band. TWO axes, worst-of:

    - Container RAM: anon+kernel % of the container's memory.max (via incus-exec;
      best-effort — the exec can itself stall under severe pressure).
    - Host-VM RAM: 100 - MemAvailable/MemTotal on the guardian's own host (no
      incus-exec -> the RELIABLE signal when the container read stalls).
    """

    enabled: bool = True
    # Container cgroup anon+kernel % of memory.max.
    container_warn_pct: float = 75.0
    container_high_pct: float = 85.0
    container_crit_pct: float = 92.0
    # Host-VM used % (100 - MemAvailable/MemTotal). Host runs more services than
    # the container cgroup and idles higher, so its tiers sit a little higher.
    host_warn_pct: float = 80.0
    host_high_pct: float = 88.0
    host_crit_pct: float = 94.0
    # Re-alert cadence while a tier is sustained. Tier increases alert immediately.
    realert_hours: float = 6.0
    # A tier is left only once the reading is this many points below its line,
    # so a reading that hovers at a line pages once, not on every crossing.
    exit_margin_pct: float = 5.0


@dataclass
class CredIntegrityConfig:
    """Guardian-side credential-file integrity watch (G.1 escalation ladder).

    The container's own awareness tick is the FIRST responder (detect + self-heal
    from the encrypted backup). The guardian is the backstop: it validates the
    same files via read-only ``incus exec`` each tick, WARNs on first sight
    (deferring to the container's self-heal), and only STEPS IN — executing the
    restore inside the container — if the corruption survives ``grace_minutes``.
    This exists for the exact window the container can't cover itself: a
    degraded/dead genesis-server whose awareness loop isn't ticking.
    """

    enabled: bool = True
    grace_minutes: int = 30          # container self-heal window before guardian steps in
    realert_hours: float = 6.0       # re-alert cadence while corruption persists
    max_restores_per_day: int = 3    # per-target guardian step-in cap
    check_timeout_s: int = 30
    restore_timeout_s: int = 60
    backup_dir: str = ""             # container-side backup path; "" = module default
    container_home: str = ""         # "" = the container's real home; set only for E2E
    # G.4 host-side credential mirror. The container mirrors the encrypted backup
    # bundle to the shared mount each awareness tick; the guardian warns if that
    # mirror goes stale (backups not landing) and keeps a host-only archive copy.
    mirror_stale_hours: float = 48.0  # WARN if the mirror's newest cred is older (8 missed 6h cycles)


@dataclass
class GitHealthConfig:
    """Guardian-side git-health watch (F.1) — the PRIMARY git-integrity detector.

    The container's awareness tick probes its own git first, but the outage this
    guards against (rootfs read-only from thin-pool exhaustion) can take the
    container's own alerting down with it. So the guardian probes LIVE via
    read-only ``incus exec`` each tick and treats the container's shared-mount
    verdict only as enrichment for the alert body.
    """

    enabled: bool = True
    confirm_ticks: int = 2       # consecutive unhealthy probes before the first WARN
    realert_hours: float = 6.0   # re-alert cadence while unhealthy persists
    check_timeout_s: int = 30    # incus exec + login shell ~1s healthy; bound a wedge


@dataclass
class GuardLayerConfig:
    """Guardian-side guard-layer watch - can the AGENT TOOLING still evaluate?

    Every other watch asks whether Genesis is healthy; this one asks whether the
    thing that REPAIRS Genesis is. It must live on the host: a broken guard layer
    bricks CC sessions, and the container-side Sentinel is itself a CC call site,
    so it would dispatch into the same broken tooling.

    ALERT-ONLY. An earlier draft carried an automatic repair verb and a grace
    window to delay it; an adversarial audit reproduced two ways that verb
    destroyed work, so it was removed rather than patched. Those knobs are
    deliberately absent rather than defaulted off - a disabled-by-default
    destructive setting is still a destructive setting one config edit away.
    """

    enabled: bool = True
    confirm_ticks: int = 2       # consecutive failing probes before the first WARN
    realert_hours: float = 6.0   # re-alert cadence while the condition persists
    check_timeout_s: int = 30    # incus exec + login shell ~1s healthy; bound a wedge


@dataclass
class RepoBundleConfig:
    """Offline git-bundle lifeline (F.4).

    The container publishes a verified ``git bundle`` of the main repo to the
    shared mount DAILY (health-gated); the guardian archives the newest bundle to
    a host-only directory the container cannot reach and WARNs when the archived
    bundle goes stale. This is the offline re-clone path for when both the
    container's local git AND the network are gone.
    """

    enabled: bool = True
    keep: int = 3  # host-side archived bundle copies (never below 1)
    # WARN if the newest verified bundle is older than this (daily cadence → 3
    # missed healthy publishes means the loop or the repo is broken).
    stale_days: float = 3.0
    realert_hours: float = 24.0  # re-alert cadence while stale persists


@dataclass
class ProvisioningConfig:
    """Hypervisor provisioning (rung 5 of the escalation ladder).

    Lets the Guardian grow the VM's virtual disk / RAM from the hypervisor
    (Proxmox) so a thin-pool with zero VG free extents can finally be extended —
    the structural fix the 2026-07 outage proved was missing. Disabled by
    default; every mutation passes a fresh per-action Telegram APPROVE/DENY gate.
    Machine specifics (host/node/vmid/disk/storage) live here in config, never
    hardcoded; only the two API token strings cross the credential bridge.

    Safety invariants encoded as config, not code constants:
    - grows are bounded per action (max_*_step_*) AND per week (max_actions_per_week)
    - a fresh capacity+due-diligence re-check runs AFTER approval, before mutating
    - node_memory_margin_mib / storage_margin_gib are headroom the grow must leave
    """

    enabled: bool = False
    provider: str = "proxmox"  # only "proxmox" implemented; ABC allows others
    api_host: str = ""         # PVE host, e.g. 192.0.2.10 — empty = unconfigured
    api_port: int = 8006
    verify_tls: bool = True     # self-signed PVE → set false per-install (documented)
    node: str = ""             # PVE node name, e.g. "pve"
    vmid: int = 0              # this container's host VM id, e.g. 100; 0 = unconfigured
    target_disk: str = "scsi1"  # the disk backing the pool's PV (prefer whole-disk PV)
    storage: str = "local-lvm"  # PVE storage the disk lives on
    # Per-action grow caps (a single approval can never exceed these).
    max_disk_step_gib: int = 32
    max_memory_step_mib: int = 4096
    # Headroom the grow must leave on the hypervisor (refuse if it would dip below).
    storage_margin_gib: int = 64
    node_memory_margin_mib: int = 8192
    # Rate cap: executed mutations allowed per rolling 7-day window.
    max_actions_per_week: int = 2
    # A recent successful backup is a precondition for an irreversible grow.
    require_recent_backup: bool = True
    backup_max_age_days: int = 14
    # vzdump backups (JIT + rotation): taken as the precondition step of a grow
    # (or on explicit ask), never on a schedule. Empty backup_storage = use
    # ``storage``. Rotation (prune to keep_last via the standalone prunebackups
    # endpoint) is the only cleanup path — deliberately no delete verb.
    backup_storage: str = ""
    backup_keep_last: int = 2
    # Backups have their own weekly cap — they never consume the grow budget
    # (and a runaway backup loop can fill a datastore just as surely as grows).
    max_backups_per_week: int = 2
    # Disk IO limit sets (#5161) are their own class too. Reversible, but each
    # is one PUT on the live VM config; 6 covers two disks plus corrections
    # (spec A AM-1).
    max_disk_limit_sets_per_week: int = 6
    # Space check: refuse a vzdump unless the backup storage has at least
    # (sum of VM disk allocation × this multiplier) free. 1.0 = incompressible
    # worst case; zstd normally does far better.
    backup_size_multiplier: float = 1.0
    # Wall bound for the whole vzdump task (start → stopped). Scales with disk
    # size and storage speed — a full-VM dump can legitimately run well over an
    # hour, so this is the project's 2h timeout floor, not a "safety" value.
    vzdump_timeout_s: int = 7200
    # Bounded wait for the Telegram APPROVE/DENY reply (guardian is oneshot).
    approval_timeout_s: int = 1800
    # Damper: don't re-propose the same autonomous pool-grow more than this often.
    min_repropose_hours: int = 24
    # Autonomous path: on pool TIER_CRIT, PROPOSE a disk grow (never execute).
    propose_on_pool_crit: bool = True


@dataclass
class GuardianConfig:
    """Top-level Guardian configuration."""

    container_name: str = "genesis"
    container_ip: str = ""  # Auto-detected at runtime if empty
    container_user: str = "ubuntu"
    health_api_port: int = 5000
    check_interval_s: int = 30
    state_dir: str = "~/.local/state/genesis-guardian"
    maintenance_file: str = "/var/lib/guardian-snapshots/.guardian-maintenance"
    # Safety cap for the gateway pause file (`<state_dir>/paused.json`, written by
    # the gateway `pause` verb across a deploy): the Guardian ignores a pause whose
    # `expires_at` is more than this far ahead (a bad writer / clock skew must not
    # mute the watchdog for hours). Setting it below a pause's TTL does NOT tighten
    # the pause — it makes that pause be rejected as too-far-ahead, silently
    # disabling the stand-down. The automated deploy caller (update.sh) writes 1800,
    # so load_config warns below 1800 (the deploy stand-down itself would break).
    # A cap in [1800, 3600) still silently drops any MANUAL `pause >cap` (the gateway
    # accepts up to 3600) — keep the 3600 default unless you accept that edge.
    gateway_pause_max_ahead_s: int = 3600
    # Container-swap invariant reconciler (swap_watch): re-assert
    # limits.memory.swap=true + live cgroup activation each tick. Kill switch
    # for hosts where swap-off is a deliberate operator choice.
    swap_reconcile_enabled: bool = True

    # Opt-in ceiling on the container's share of HOST swap, as a percentage of
    # host SwapTotal (not bytes — this is the one knob here expressed as a
    # percentage rather than an absolute, so it tracks the pool if the host's
    # swap grows or shrinks). None (the public default) means unmanaged:
    # swap_watch neither sets nor removes a ceiling. SWAP_CEILING_OFF ("off")
    # removes one (limits.memory.swap back to true, a finite live cap lifted
    # to max). Install-local: set in the deployed guardian.yaml, never in the
    # repo's shipped template. Validated in _finalize (bool handled first —
    # bool is an int subclass, and YAML reads a bare `off`, `no` or `false` as
    # False, which therefore means off too; a QUOTED "false" or "no" is just
    # an unknown string and is ignored, only "off" is the word; a huge or
    # non-finite or out-of-range number warns and falls back to None, never
    # to 0, since 0 would mean swap-off, the opposite of this reconciler's
    # whole purpose).
    swap_ceiling_pct: float | str | None = None

    # Host VM details — used by container for bidirectional monitoring (SSH → gateway)
    host_ip: str = ""      # Auto-detected by installer; empty = not installed
    host_user: str = ""    # Host VM username

    probes: ProbeConfig = field(default_factory=ProbeConfig)
    suspicious: SuspiciousChecksConfig = field(default_factory=SuspiciousChecksConfig)
    confirmation: ConfirmationConfig = field(default_factory=ConfirmationConfig)
    alert: AlertConfig = field(default_factory=AlertConfig)
    cc: CCConfig = field(default_factory=CCConfig)
    briefing: BriefingConfig = field(default_factory=BriefingConfig)
    snapshots: SnapshotConfig = field(default_factory=SnapshotConfig)
    recovery: RecoveryConfig = field(default_factory=RecoveryConfig)
    storage_pool: StoragePoolConfig = field(default_factory=StoragePoolConfig)
    memory_tiers: MemoryTiersConfig = field(default_factory=MemoryTiersConfig)
    cred_integrity: CredIntegrityConfig = field(default_factory=CredIntegrityConfig)
    git_health: GitHealthConfig = field(default_factory=GitHealthConfig)
    guard_layer: GuardLayerConfig = field(default_factory=GuardLayerConfig)
    repo_bundle: RepoBundleConfig = field(default_factory=RepoBundleConfig)
    provisioning: ProvisioningConfig = field(default_factory=ProvisioningConfig)

    @property
    def health_url(self) -> str:
        ip = self.container_ip or self._detect_container_ip()
        return f"http://{ip}:{self.health_api_port}"

    def _detect_container_ip(self) -> str:
        """Auto-detect container IP via incus list. Cache result.

        Prefers eth0 over tailscale interfaces — Tailscale IPs may not
        be routable from the host depending on network configuration.
        """
        import subprocess
        try:
            result = subprocess.run(
                ["incus", "list", self.container_name, "-f", "csv", "-c", "4"],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode == 0:
                import re
                ip = None
                # Prefer eth0, then any non-tailscale interface, then first IP
                eth0_match = re.search(
                    r"(\d+\.\d+\.\d+\.\d+)\s*\(eth0\)", result.stdout,
                )
                if eth0_match:
                    ip = eth0_match.group(1)
                else:
                    for m in re.finditer(
                        r"(\d+\.\d+\.\d+\.\d+)\s*\((\w+)\)", result.stdout,
                    ):
                        if "tailscale" not in m.group(2):
                            ip = m.group(1)
                            break
                    else:
                        # Last resort: first IP found
                        fallback = re.search(
                            r"(\d+\.\d+\.\d+\.\d+)", result.stdout,
                        )
                        if fallback:
                            ip = fallback.group(1)
                if ip:
                    self.container_ip = ip  # Cache for future calls
                    return ip
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            pass
        logger.warning("Cannot auto-detect container IP for '%s'", self.container_name)
        return "127.0.0.1"  # Safe fallback — will fail health probes, not crash

    @property
    def state_path(self) -> Path:
        return Path(self.state_dir).expanduser()

    @property
    def shared_path(self) -> Path:
        """Host-side root of the container's ~/.genesis/shared mount."""
        return self.state_path / self.briefing.shared_subdir

    @property
    def briefing_path(self) -> Path:
        """Full path to the Guardian briefing file on the host."""
        return (
            self.state_path
            / self.briefing.shared_subdir
            / "briefing"
            / self.briefing.briefing_filename
        )

    @property
    def findings_path(self) -> Path:
        """Directory for Guardian diagnosis result files on the host.

        Maps to ~/.genesis/shared/findings/ inside the container via
        the Incus shared mount.
        """
        return self.state_path / self.briefing.shared_subdir / "findings"


def _env_override(config: GuardianConfig) -> GuardianConfig:
    """Apply environment variable overrides to config values."""
    env_map = {
        "GUARDIAN_CONTAINER_NAME": ("container_name", str),
        "GUARDIAN_CONTAINER_IP": ("container_ip", str),
        "GUARDIAN_CONTAINER_USER": ("container_user", str),
        "GUARDIAN_HEALTH_PORT": ("health_api_port", int),
        "GUARDIAN_CHECK_INTERVAL": ("check_interval_s", int),
        "GUARDIAN_STATE_DIR": ("state_dir", str),
        "GUARDIAN_TELEGRAM_BOT_TOKEN": None,  # handled separately
        "GUARDIAN_TELEGRAM_CHAT_ID": None,
        "GUARDIAN_TELEGRAM_THREAD_ID": None,
        "GUARDIAN_CC_ENABLED": None,
        "GUARDIAN_CC_MODEL": None,
        "GUARDIAN_CC_PATH": None,
    }

    for env_var, mapping in env_map.items():
        val = os.environ.get(env_var)
        if val is None:
            continue
        if mapping is not None:
            attr, typ = mapping
            setattr(config, attr, typ(val))

    # Alert config overrides
    for env_var, attr in [
        ("GUARDIAN_TELEGRAM_BOT_TOKEN", "telegram_bot_token"),
        ("GUARDIAN_TELEGRAM_CHAT_ID", "telegram_chat_id"),
        ("GUARDIAN_TELEGRAM_THREAD_ID", "telegram_thread_id"),
    ]:
        val = os.environ.get(env_var)
        if val is not None:
            setattr(config.alert, attr, val)

    # CC config overrides
    for env_var, attr, typ in [
        ("GUARDIAN_CC_ENABLED", "enabled", lambda v: v.lower() in ("1", "true", "yes")),
        ("GUARDIAN_CC_MODEL", "model", str),
        ("GUARDIAN_CC_EFFORT", "effort", str),
        ("GUARDIAN_CC_TIMEOUT", "timeout_s", int),
        ("GUARDIAN_CC_MAX_TURNS", "max_turns", int),
        ("GUARDIAN_CC_PATH", "path", str),
    ]:
        val = os.environ.get(env_var)
        if val is not None:
            setattr(config.cc, attr, typ(val))

    # Provisioning kill-switch — env can force-disable a config-enabled adapter
    # (an operator escape hatch) or enable one for a live test.
    prov_enabled = os.environ.get("GUARDIAN_PROVISIONING_ENABLED")
    if prov_enabled is not None:
        config.provisioning.enabled = prov_enabled.lower() in ("1", "true", "yes")

    return config


def _build_sub(cls: type, raw: dict, key: str) -> object:
    """Build a sub-config dataclass from a YAML dict section."""
    section = raw.get(key, {})
    if not isinstance(section, dict):
        return cls()
    valid_fields = {f.name for f in dataclasses.fields(cls)}
    return cls(**{k: v for k, v in section.items() if k in valid_fields})


# Provisioning override lives in the guardian STATE dir (not the git checkout),
# so `configure-provisioning` can land host-specific provisioning config that
# survives `update.sh` guardian redeploys without editing (or skip-worktree-ing)
# the tracked guardian.yaml.
_PROVISIONING_OVERRIDE_FILE = "provisioning.local.yaml"


def _coerce_provisioning_value(default: object, value: object) -> object:
    """Coerce a raw override value to the ProvisioningConfig field's type.

    bool is checked before int (bool is an int subclass). Accepts real YAML
    types (already correct) or strings (from the ``key=value`` CLI path).
    """
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if isinstance(default, int):
        return int(value)
    if isinstance(default, float):
        return float(value)
    return str(value)


def write_provisioning_override(state_dir: str, params: dict) -> Path:
    """Write/replace the provisioning override file; return its path.

    Only keys valid on ProvisioningConfig are accepted — an unknown key raises
    ValueError so a typo can't silently no-op. No secrets belong here (the two
    Proxmox tokens cross the credential bridge, never this file).
    """
    defaults = {f.name: f.default for f in dataclasses.fields(ProvisioningConfig)}
    coerced: dict = {}
    for k, v in params.items():
        if k not in defaults:
            raise ValueError(f"unknown provisioning field: {k!r}")
        coerced[k] = _coerce_provisioning_value(defaults[k], v)
    state_path = Path(state_dir).expanduser()
    state_path.mkdir(parents=True, exist_ok=True)
    dest = state_path / _PROVISIONING_OVERRIDE_FILE
    # Atomic write: a mid-write kill must never leave a truncated override
    # (it would be ignored and fall back to defaults, but a clean swap is free).
    tmp = dest.with_suffix(".tmp")
    with open(tmp, "w") as f:
        yaml.safe_dump({"provisioning": coerced}, f, default_flow_style=False, sort_keys=True)
    os.replace(tmp, dest)
    return dest


def _apply_provisioning_override(config: GuardianConfig) -> None:
    """Merge the state-dir provisioning override onto the loaded config.

    An absent or unreadable file is a silent no-op — a broken override must
    never crash a guardian check cycle. Only fields valid on ProvisioningConfig
    are applied; env overrides (incl. the GUARDIAN_PROVISIONING_ENABLED kill
    switch) run AFTER this, so they always win.
    """
    override = config.state_path / _PROVISIONING_OVERRIDE_FILE
    try:
        if not override.exists():
            return
        with open(override) as f:
            raw = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("Ignoring unreadable provisioning override %s: %s", override, exc)
        return
    section = raw.get("provisioning") if isinstance(raw, dict) and "provisioning" in raw else raw
    if not isinstance(section, dict):
        return
    valid = {f.name for f in dataclasses.fields(ProvisioningConfig)}
    applied = False
    for k, v in section.items():
        if k in valid:
            setattr(config.provisioning, k, v)
            applied = True
    if applied:
        logger.info("Applied provisioning override from %s", override)


def _finalize(config: GuardianConfig) -> GuardianConfig:
    """Apply the provisioning override then env overrides (env wins)."""
    _apply_provisioning_override(config)
    config = _env_override(config)
    # The gateway pause cap is an anti-absurdity guard (a bad writer/clock must
    # never mute the watchdog for hours), NOT a policy knob to tighten below the
    # caller TTLs. A cap under 1800 — the default TTL update.sh writes — makes
    # even a bare `pause` file be rejected as too-far-ahead, so the gateway
    # reports success while run_check keeps monitoring: the deploy stand-down
    # silently never engages. Fail direction is safe (monitor, not mute), but the
    # feature is disabled, so warn loudly rather than fail silently.
    if config.gateway_pause_max_ahead_s < 1800:
        logger.warning(
            "gateway_pause_max_ahead_s=%ds is below the 1800s default deploy "
            "pause TTL — pause files will be rejected as too-far-ahead and the "
            "deploy stand-down will NOT engage. Set it >= the largest caller TTL.",
            config.gateway_pause_max_ahead_s,
        )

    # swap_ceiling_pct: a percentage of HOST SwapTotal, never a byte count —
    # tolerate None (default), "off" (or YAML's bare off, i.e. False) and a
    # plain int/float in (0, 100]; anything else falls back to None
    # (unmanaged), loudly. Never falls back to 0:
    # 0 would mean "cap swap at nothing", the opposite of what this knob is
    # for, and would hand swap_watch a target that disables swap outright.
    pct = config.swap_ceiling_pct
    if pct is not None:
        # YAML 1.1 reads a bare `off` as boolean False, so False is the same
        # request as the string "off" (any case). True has no such meaning.
        if pct is False or (isinstance(pct, str) and pct.strip().lower() == SWAP_CEILING_OFF):
            config.swap_ceiling_pct = SWAP_CEILING_OFF
        elif isinstance(pct, bool) or not isinstance(pct, (int, float)):
            logger.warning(
                "swap_ceiling_pct=%r is not a number or 'off' — ignoring (the "
                "ceiling stays unmanaged). Set a number greater than 0 and at "
                "most 100, or off to remove a ceiling.",
                pct,
            )
            config.swap_ceiling_pct = None
        elif isinstance(pct, int) and not (0 < pct <= 100):
            # Caught before any float conversion: an oversized YAML int (e.g.
            # ~300+ digits) makes math.isfinite(float(pct)) raise OverflowError
            # rather than returning False, which would abort config loading
            # entirely instead of the intended "warn and ignore" (architect
            # review on the stacked rework PR, 2026-10-08). Any such int is
            # necessarily out of (0, 100] anyway, so this range check alone
            # rejects it with no conversion ever attempted.
            logger.warning(
                "swap_ceiling_pct=%r is out of range — ignoring (the ceiling "
                "stays unmanaged). Must be greater than 0 and at most 100.",
                pct,
            )
            config.swap_ceiling_pct = None
        elif not math.isfinite(pct) or not (0 < pct <= 100):
            logger.warning(
                "swap_ceiling_pct=%r is out of range — ignoring (the ceiling "
                "stays unmanaged). Must be greater than 0 and at most 100.",
                pct,
            )
            config.swap_ceiling_pct = None
        else:
            config.swap_ceiling_pct = float(pct)

    return config


def config_file_path() -> Path:
    """The guardian.yaml this process loads: ``GUARDIAN_CONFIG``, else the default."""
    return Path(os.environ.get("GUARDIAN_CONFIG", str(_DEFAULT_CONFIG_PATH)))


def load_config(path: Path | None = None) -> GuardianConfig:
    """Load Guardian config from YAML with env var overrides.

    Returns sensible defaults if the config file is missing.
    """
    config_path = path or config_file_path()

    if not config_path.exists():
        logger.info("Guardian config not found at %s, using defaults", config_path)
        return _finalize(GuardianConfig())

    with open(config_path) as f:
        raw = yaml.safe_load(f) or {}

    # Top-level scalar fields
    top_fields = {
        "container_name", "container_ip", "container_user",
        "health_api_port", "check_interval_s", "state_dir",
        "host_ip", "host_user", "maintenance_file",
        "swap_reconcile_enabled", "swap_ceiling_pct", "gateway_pause_max_ahead_s",
    }
    top_kwargs = {k: v for k, v in raw.items() if k in top_fields}

    config = GuardianConfig(
        **top_kwargs,
        probes=_build_sub(ProbeConfig, raw, "probes"),
        suspicious=_build_sub(SuspiciousChecksConfig, raw, "suspicious"),
        confirmation=_build_sub(ConfirmationConfig, raw, "confirmation"),
        alert=_build_sub(AlertConfig, raw, "alert"),
        cc=_build_sub(CCConfig, raw, "cc"),
        briefing=_build_sub(BriefingConfig, raw, "briefing"),
        snapshots=_build_sub(SnapshotConfig, raw, "snapshots"),
        recovery=_build_sub(RecoveryConfig, raw, "recovery"),
        storage_pool=_build_sub(StoragePoolConfig, raw, "storage_pool"),
        memory_tiers=_build_sub(MemoryTiersConfig, raw, "memory_tiers"),
        cred_integrity=_build_sub(CredIntegrityConfig, raw, "cred_integrity"),
        git_health=_build_sub(GitHealthConfig, raw, "git_health"),
        guard_layer=_build_sub(GuardLayerConfig, raw, "guard_layer"),
        repo_bundle=_build_sub(RepoBundleConfig, raw, "repo_bundle"),
        provisioning=_build_sub(ProvisioningConfig, raw, "provisioning"),
    )

    return _finalize(config)


def load_secrets(path: Path | None = None) -> dict[str, str]:
    """Load secrets from a dotenv-style file (key=value lines).

    Used for Telegram bot token and chat ID on the host VM.
    """
    secrets_path = path or Path(
        os.environ.get("GUARDIAN_SECRETS", "~/.local/share/genesis-guardian/secrets.env")
    ).expanduser()

    if not secrets_path.exists():
        logger.warning("Guardian secrets file not found at %s", secrets_path)
        return {}

    secrets: dict[str, str] = {}
    for line in secrets_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            key, _, value = line.partition("=")
            key = key.strip()
            # Handle 'export KEY=value' syntax
            if key.startswith("export "):
                key = key[7:].strip()
            # Strip optional quotes
            value = value.strip().strip("'\"")
            secrets[key] = value

    return secrets
