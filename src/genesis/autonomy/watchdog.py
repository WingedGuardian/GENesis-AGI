"""Watchdog — monitors Genesis infrastructure health via status.json staleness.

Design:
  - Reads ~/.genesis/status.json (written per awareness tick by StatusFileWriter)
  - If stale beyond threshold → bridge/runtime may be dead
  - Before restart: validates config (secrets.env, bridge code syntax)
  - NEVER modifies files, NEVER runs git, NEVER attempts code self-repair
  - On validation failure: refuse to restart, log loudly, exit non-zero

Mutual monitoring:
  - Watchdog monitors Genesis via status.json staleness
  - Genesis monitors watchdog via runtime.job_health (watchdog reports heartbeat)
  - systemd Restart=on-failure catches crashes of either
"""

from __future__ import annotations

import importlib.util
import json
import logging
import math
import os
import py_compile
import subprocess
import time
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from genesis.autonomy.types import WatchdogAction
from genesis.db.integrity import database_is_quarantined
from genesis.env import genesis_db_path, update_in_progress
from genesis.env import secrets_path as default_secrets_path
from genesis.util import startup_progress
from genesis.util.systemd import systemctl_env

if TYPE_CHECKING:
    from genesis.autonomy.remediation import RemediationRegistry

# outreach_fn signature: async (severity, title, body) -> None
OutreachFn = Callable[[str, str, str], Coroutine[Any, Any, None]]

logger = logging.getLogger(__name__)

# I/O culprit sample (_log_io_culprits): the top 5 readers/writers over 1 s.
# 1 s because the stalls it explains last minutes (READ 2026-10-07 from this watchdog's
# own log: full avg10 over 25% at 5 of the 6 five-minute ticks from 22:09Z to 22:34Z), and it
# runs only while pressure is already high.
_IO_CULPRIT_TOP_N = 5
_IO_CULPRIT_SAMPLE_S = 1.0
# How far ahead of now a persisted restart timestamp may sit and still count.
# A later one (a corrupt write, or a clock that jumped forward and was then
# corrected) makes `now - ts` negative: the flap window counts it on every tick
# and neither prune ever removes it, so the target would never be restarted.
# The slack absorbs ordinary clock adjustment between two writes.
_FUTURE_TS_SLACK_S = 300.0
# A startup integrity check still advancing after this long is reported once
# (advisory; the watchdog keeps leaving it alone). #5988.
_STARTUP_PROGRESS_ALERT_S = 2 * 3600


def _rate(bytes_per_s: float) -> str:
    """A byte rate in MB/s, or KB/s below 1 MB/s so small rates do not read as 0.0."""
    if bytes_per_s >= 1e6:
        return f"{bytes_per_s / 1e6:.1f}MB/s"
    return f"{bytes_per_s / 1e3:.0f}KB/s"
_DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent.parent.parent / "config" / "autonomy.yaml"

# Restart reasons persisted under an older name, normalised once on load.
# ~/.genesis/watchdog_state.json survives upgrades, so a rename that stopped
# matching the old entries would silently reset the flap counter for a full
# flap_window (6h) — granting flap_threshold extra unrestrained restarts on a
# service that is ALREADY flapping.
#
# Normalising on load rather than matching aliases at compare time keeps the
# flap filter a plain equality, self-heals the persisted `last_reason` the
# dashboard renders, and leaves no alias set that could be written without its
# own current name (which would stop a reason matching its own go-forward
# history). `restart_history` is pruned to flap_window_s on every write, so this
# shim goes inert on its own within one window of the rename.
_LEGACY_REASONS: dict[str, str] = {
    # Renamed once the watchdog's target became genesis-server: `_detect_genesis_service`
    # prefers genesis-server whenever that unit FILE is installed, so the old label
    # named a unit this never monitors.
    "bridge_inactive": "target_inactive",
}


class WatchdogChecker:
    """Stateless health checker — called by systemd timer or standalone script.

    Each invocation checks status.json, decides action, and returns it.
    State (backoff counters) lives in a small JSON sidecar file.
    """

    def __init__(
        self,
        *,
        status_file: str | Path = "~/.genesis/status.json",
        staleness_threshold_s: int = 300,
        max_restart_attempts: int = 5,
        backoff_initial_s: int = 10,
        backoff_max_s: int = 300,
        config_validation: bool = True,
        bridge_module: str = "genesis.channels.bridge",
        secrets_path: str | Path | None = None,
        state_file: str | Path = "~/.genesis/watchdog_state.json",
        stabilization_s: int = 120,
        flap_window_s: int = 21600,
        flap_threshold: int = 3,
        flap_backoff_max_s: int = 7200,
        liveness_url: str = "http://127.0.0.1:5000/api/genesis/liveness",
        liveness_lag_suppress_ms: float = 1000.0,
        liveness_sample_stale_s: float = 120.0,
        liveness_max_starved_skips: int = 6,
        liveness_db_busy_s: float = 30.0,
        liveness_db_progress_s: float = 600.0,
        max_bootstrap_grace_skips: int = 4,
        remediation_registry: RemediationRegistry | None = None,
        outreach_fn: OutreachFn | None = None,
    ) -> None:
        self._status_path = Path(status_file).expanduser()
        self._staleness_threshold = staleness_threshold_s
        self._max_restarts = max_restart_attempts
        self._backoff_initial = backoff_initial_s
        self._backoff_max = backoff_max_s
        self._validate_config = config_validation
        self._bridge_module = bridge_module
        resolved_secrets = secrets_path or default_secrets_path()
        self._secrets_path = Path(resolved_secrets).expanduser()
        self._state_path = Path(state_file).expanduser()
        self._stabilization_s = stabilization_s
        self._flap_window_s = flap_window_s
        self._flap_threshold = flap_threshold
        self._flap_backoff_max_s = flap_backoff_max_s
        self._liveness_url = liveness_url
        self._liveness_lag_suppress_ms = liveness_lag_suppress_ms
        self._liveness_sample_stale_s = liveness_sample_stale_s
        self._liveness_max_starved_skips = liveness_max_starved_skips
        self._liveness_db_busy_s = liveness_db_busy_s
        self._liveness_db_progress_s = liveness_db_progress_s
        self._max_bootstrap_grace_skips = max_bootstrap_grace_skips
        self._remediation_registry = remediation_registry
        self._outreach_fn = outreach_fn
        self._target_service = self._detect_target_service()
        self._last_active_state: str | None = None

    @property
    def target_service(self) -> str:
        """The systemd service name this watchdog monitors."""
        return self._target_service

    def _detect_target_service(self) -> str:
        """Auto-detect which Genesis service to monitor.

        Reuses the canonical detector (``observability.service_status``): it
        probes whether the genesis-server unit FILE is installed
        (``list-unit-files``) and prefers it whenever it is — enabled or not,
        running or not — falling back to the legacy relay only when that unit is
        genuinely absent. It never targets the
        deprecated relay when genesis-server is present (the 2026-07-02 §7
        recovery bug: restarting an inactive unit "succeeds" but hides
        genesis-server crash loops) while still recovering a relay-only legacy
        install. Single call at construction — imported lazily to keep the
        module import graph acyclic.
        """
        from genesis.observability.service_status import _detect_genesis_service

        return _detect_genesis_service()[0]

    @classmethod
    def from_yaml(cls, path: str | Path | None = None) -> WatchdogChecker:
        config_path = Path(path) if path else _DEFAULT_CONFIG_PATH
        try:
            data = yaml.safe_load(config_path.read_text())
            wd = data.get("watchdog", {})
            return cls(
                status_file=wd.get("status_file", "~/.genesis/status.json"),
                staleness_threshold_s=wd.get("staleness_threshold_seconds", 300),
                max_restart_attempts=wd.get("max_restart_attempts", 5),
                backoff_initial_s=wd.get("backoff_initial_seconds", 10),
                backoff_max_s=wd.get("backoff_max_seconds", 300),
                config_validation=wd.get("config_validation", True),
                stabilization_s=wd.get("stabilization_seconds", 120),
                flap_window_s=wd.get("flap_window_seconds", 21600),
                flap_threshold=wd.get("flap_threshold", 3),
                flap_backoff_max_s=wd.get("flap_backoff_max_seconds", 7200),
                liveness_url=wd.get(
                    "liveness_url", "http://127.0.0.1:5000/api/genesis/liveness"
                ),
                liveness_lag_suppress_ms=wd.get("liveness_lag_suppress_ms", 1000.0),
                liveness_sample_stale_s=wd.get("liveness_sample_stale_s", 120.0),
                liveness_max_starved_skips=wd.get("liveness_max_starved_skips", 6),
                liveness_db_busy_s=wd.get("liveness_db_busy_s", 30.0),
                liveness_db_progress_s=wd.get("liveness_db_progress_s", 600.0),
                max_bootstrap_grace_skips=wd.get("max_bootstrap_grace_skips", 4),
            )
        except (yaml.YAMLError, OSError, AttributeError):
            logger.warning("Failed to load watchdog config — using defaults", exc_info=True)
            return cls()

    def check(self) -> WatchdogAction:
        """Run a single health check. Returns the recommended action."""
        # 0. Always record that we ran (enables watchdog staleness detection)
        self._record_check()

        # 0.25. Proactive memory pressure check — reclaim before OOM fires
        self._check_memory_pressure()

        # 0.3. I/O pressure check — detect thrashing before it freezes the container
        self._check_io_pressure()

        # 0.5. Quick check: is the bridge process even running?
        bridge_active = self._is_bridge_active()
        if bridge_active is False:
            starting = self._unit_starting()
            if starting:
                # A unit's start step (the boot repair of #3492, for one) is
                # still running; a restart now would SIGTERM it. systemd's own
                # TimeoutStartSec bounds it, so nothing is recorded here.
                logger.info(
                    "systemd is starting %s (%s); its own start bounds that",
                    self._target_service, starting,
                )
                return WatchdogAction.SKIP
            if self._bridge_exited_unconfigured():
                logger.info(
                    "%s exited unconfigured (exit 2) — skipping restart",
                    self._target_service,
                )
                return WatchdogAction.SKIP
            logger.warning(
                "%s is not active — skipping staleness check, going to restart logic",
                self._target_service,
            )
            # Fall through to backoff/validation/restart below
            state = self._load_state()
            return self._restart_if_allowed(state, reason="target_inactive")

        # 1. Read status.json
        status = self._read_status()
        if status is None:
            logger.error("Status file missing at %s — cannot determine health", self._status_path)
            return WatchdogAction.NOTIFY

        # 2. Check staleness
        staleness_s = self._compute_staleness(status)
        if staleness_s is None:
            logger.error("Status file has no valid timestamp")
            return WatchdogAction.NOTIFY

        if staleness_s <= self._staleness_threshold:
            logger.debug("Status file fresh (%.0fs old, threshold %ds)", staleness_s, self._staleness_threshold)
            # Check for zombie schedulers: process alive but scheduler dead.
            zombie = self._check_scheduler_heartbeats(status)
            if zombie:
                # Don't restart during heavy workload — staleness is expected
                # (dream cycle runs 15-35 min, during which surplus doesn't dispatch).
                heavy = status.get("heavy_workload")
                if heavy:
                    logger.info(
                        "Zombie detected (%s) but heavy workload active (%s) — skipping",
                        ", ".join(zombie), heavy,
                    )
                    return WatchdogAction.SKIP

                # Don't restart if server just started — timestamps are stale
                # from the previous process and will be refreshed shortly.
                uptime = status.get("uptime_s")
                if uptime is not None and uptime < self._stabilization_s:
                    logger.info(
                        "Zombie detected but server just started (%.0fs < %ds) — skipping",
                        uptime, self._stabilization_s,
                    )
                    return WatchdogAction.SKIP

                # A fresh file can be the PREVIOUS process's, with its dead
                # heartbeats: a first boot still advancing its startup is not a
                # zombie (#5988), by the same rule as the stale branch below.
                if self._still_starting():
                    return WatchdogAction.SKIP

                # ...but `uptime_s` belongs to whichever process WROTE the
                # file. When a restart lands while the previous status.json is
                # still inside the freshness window, that file is retained: its
                # `uptime_s` is the PRIOR runtime's (stamped from that process's
                # own bootstrap — see status_writer.py `_bootstrap_completed_at`)
                # and its scheduler heartbeats describe a runtime that no longer
                # exists. A large `uptime_s` therefore cannot establish that THIS
                # process is old, and the first tick after boot would restart a
                # healthy, still-bootstrapping server — the same defect the stale
                # branch below closes, via the fresh/zombie path instead.
                # systemd's clock is the only reading tied to the CURRENT
                # activation: a status file older than the unit's own uptime was
                # written before the service started. (Mixed clock domains, and
                # CLOCK_REALTIME steps BOTH ways: a forward step inflates
                # `staleness_s`, erring toward suppression, which the counter
                # bounds; a backward step deflates it, so the grace simply does
                # not fire and this branch restarts as it did before it existed.)
                service_uptime = self._service_uptime_s()
                if (
                    service_uptime is not None
                    and staleness_s > service_uptime
                    and self._grant_bootstrap_grace(
                        service_uptime,
                        context=(
                            f"Zombie heartbeats ({', '.join(zombie)}) but the "
                            f"status file ({staleness_s:.0f}s old) predates this "
                            f"activation of {self._target_service} "
                            f"({service_uptime:.0f}s ago), so they belong to the "
                            f"previous process"
                        ),
                    )
                ):
                    return WatchdogAction.SKIP
                # An exhausted / unpersisted grace falls through to the normal
                # zombie-restart path below.

                # Connectivity forgiveness (PR-2): a zombie scheduler during a
                # network outage is surplus dispatch stalled on dead-network
                # provider calls — a restart cannot fix an ISP outage (it just
                # wipes in-memory circuit-breaker state and re-walks the dead
                # chain slowly). Skip while the network is degraded/offline.
                if self._network_suppresses_restart(status):
                    logger.info(
                        "Zombie detected (%s) but network degraded/offline "
                        "(fresh probe) — restart can't fix connectivity, skipping",
                        ", ".join(zombie),
                    )
                    return WatchdogAction.SKIP

                logger.warning(
                    "Zombie scheduler detected: %s — triggering restart",
                    ", ".join(zombie),
                )
                state = self._load_state()
                return self._restart_if_allowed(state, reason="zombie_scheduler")
            self._reset_state()
            return WatchdogAction.SKIP  # Healthy — no action needed

        # 2.5. A first boot still advancing its startup integrity check, or just
        # past it, is slow, not dead (#5988): a cold 1.6 GB check ran 17 min and
        # was restarted mid-way. The record is live only for the unit's current
        # invocation, while systemd has not restarted it (NRestarts 0), and only
        # while SQLite advanced within startup_progress.FRESH_S, so a stalled
        # check or a crash loop falls through to the bounded grace below, whose
        # counter this leaves untouched.
        if self._still_starting():
            return WatchdogAction.SKIP

        # 3. Bootstrap grace: a file stale from BEFORE the service started says
        # nothing about THIS process — after an outage the status.json predates
        # the boot, so raw staleness is guaranteed huge while the server is
        # still mid-bootstrap (2026-09-08: 22,583s-stale file, server 49s into
        # a ~2min bootstrap, SIGKILLed on both boots that day). Service start
        # is the freshness epoch: until the unit's own uptime exceeds the
        # staleness threshold, the file cannot yet be expected fresh. A wedged
        # (still-active) server restarts once its uptime crosses the threshold.
        # A RESTARTING server is the hole: ActiveEnter resets on every
        # activation, so a crash-loop that stays `active` at tick time would
        # renew the grace forever — which is why the grace is bounded by an
        # explicit skip counter (like every other suppression in this file),
        # not by uptime alone. The counter clears with the rest of the state at
        # _reset_state's FULL-reset branch (its post-restart stabilization
        # cooldown branch preserves the count on purpose, exactly like
        # consecutive_failures), so a healthy bootstrap spends at most one skip.
        # A failed probe suppresses nothing. The zombie branch needs no
        # equivalent: it runs only on a FRESH file, already uptime_s-checked.
        service_uptime = self._service_uptime_s()
        if (
            service_uptime is not None
            and service_uptime < self._staleness_threshold
            and self._grant_bootstrap_grace(
                service_uptime,
                context=(
                    f"Status file stale ({staleness_s:.0f}s) but "
                    f"{self._target_service} started only {service_uptime:.0f}s "
                    f"ago (< {self._staleness_threshold}s threshold)"
                ),
            )
        ):
            return WatchdogAction.SKIP
        # An exhausted / unpersisted grace falls through to the normal
        # stale-restart path below.

        logger.warning(
            "Status file stale: %.0fs old (threshold %ds) — %s may be down",
            staleness_s, self._staleness_threshold, self._target_service,
        )

        # 4. Stale — attempt restart via shared logic
        state = self._load_state()
        return self._restart_if_allowed(state, reason="stale_status_restart")

    def _still_starting(self) -> bool:
        """True ⇒ SKIP: the target's first boot is still advancing its startup.

        Logs it, and queues the one advisory alert past 2 h. Shared by the stale
        and zombie branches; the bounded bootstrap grace is not consulted.
        """
        progress = self._startup_progress()
        if progress is None:
            return False
        age = time.time() - progress["started_at"]
        logger.info(
            "%s still starting: %s, %d steps, %.0fs — skipping",
            self._target_service, progress["phase"], progress["steps"], age,
        )
        if age > _STARTUP_PROGRESS_ALERT_S:
            self._alert_slow_startup(progress, age)
        return True

    def _startup_progress(self) -> dict | None:
        """The target's live startup-progress record (#5988), or None.

        None, which leaves every pre-existing path in charge, whenever systemd
        cannot be read, the unit has been restarted by systemd itself, has no
        main process, or the record is missing, stale, or not written by this
        invocation's main process (a child inheriting INVOCATION_ID is not).
        """
        unit = _unit_state(self._target_service)
        if unit is None or unit.get("NRestarts") != "0":
            return None
        main_pid = unit.get("MainPID", "")
        if not main_pid.isdigit() or int(main_pid) == 0:
            return None
        return startup_progress.read_live(unit.get("InvocationID", ""), pid=int(main_pid))

    def _alert_slow_startup(self, progress: dict, age: float) -> None:
        """ONE advisory alert per invocation for a startup check past 2 h. Same
        queue as ``_alert_grace_exhausted``; no action is taken. Never raises."""
        state = self._load_state()
        if state.get("startup_progress_alerted") == progress["invocation_id"]:
            return
        key = "watchdog:slow-startup"
        try:
            from genesis.env import alert_queue_root
            from genesis.guardian.alert import queue as alert_queue

            root = alert_queue_root()
            queued = alert_queue.enqueue_alert(
                root,
                severity="warning",
                source="watchdog",
                title="Startup integrity check still running after 2 h",
                body=(
                    f"{self._target_service} has been in its startup phase "
                    f"'{progress['phase']}' for {age / 60:.0f} min and is still "
                    f"advancing ({progress['steps']} steps). The watchdog keeps "
                    "leaving it to finish. Check the disk it reads from: "
                    "journalctl --user -u genesis-server -n 50"
                ),
                dedupe_key=key,
            )
            # False is a failed write as well as a deduplicated one (the queue
            # never raises): only an entry that is really queued marks this
            # invocation, so a lost write is retried on the next tick.
            if not queued and not any(
                e.get("dedupe_key") == key for _p, e in alert_queue.list_queued(root)
            ):
                return
        except Exception:
            logger.debug("Failed to enqueue slow-startup alert", exc_info=True)
            return
        state["startup_progress_alerted"] = progress["invocation_id"]
        self._save_state(state)

    def _grant_bootstrap_grace(self, service_uptime: float, *, context: str) -> bool:
        """Consume one bounded bootstrap-grace slot. True ⇒ suppress this cycle.

        Shared by the two branches that can be handed a status.json written
        BEFORE the current activation: the stale branch (file older than the
        staleness threshold) and the zombie branch (file still inside the
        freshness window, but carrying the previous process's heartbeats and
        `uptime_s`). They share ONE counter deliberately — a crash loop must
        not get a fresh budget per branch, and the counter clears for both when
        a fresh status file reaches ``_reset_state``'s full-reset branch.

        Returns False — do not suppress — in exactly two cases: the bound is
        spent (logged + alerted once), or the incremented counter did not
        persist. The second matters because an unwritable state file would
        otherwise reload the old count on every oneshot invocation and re-grant
        the same slot forever, which is precisely the unbounded grace the
        counter exists to close.
        """
        state = self._load_state()
        skips = self._coerce_counter(state.get("bootstrap_grace_skips")) + 1
        if skips > self._max_bootstrap_grace_skips:
            logger.error(
                "Bootstrap grace exhausted (%d skips): %s keeps presenting a "
                "young uptime without ever writing a fresh status file — "
                "likely a restart loop; no longer suppressing. (%s)",
                skips - 1, self._target_service, context,
            )
            self._alert_grace_exhausted(service_uptime, skips - 1)
            return False

        state["bootstrap_grace_skips"] = skips
        if not self._save_state(state):
            logger.error(
                "Bootstrap grace NOT granted: skip counter could not be "
                "persisted — falling through to normal handling. (%s)",
                context,
            )
            return False

        logger.info(
            "%s — bootstrap grace %d/%d, skipping",
            context, skips, self._max_bootstrap_grace_skips,
        )
        return True

    def _service_uptime_s(self) -> float | None:
        """Seconds since the target unit entered active, or None if unknowable.

        Reads systemd's MONOTONIC ActiveEnter timestamp so a wall-clock step
        during boot (a containerized install's clock is stepped by the host
        rather than disciplined by a local NTP daemon) cannot fake a large
        uptime. Never raises: unit absent, systemd
        unreachable, or unparsable output all return None, and the caller
        falls through to the pre-existing restart path — the grace suppresses
        only on a positive young reading.
        """
        try:
            result = subprocess.run(
                ["systemctl", "--user", "show", self._target_service,
                 "--property=ActiveEnterTimestampMonotonic", "--value"],
                capture_output=True, text=True, timeout=5, env=systemctl_env(),
            )
            raw = (result.stdout or "").strip()
            if result.returncode != 0 or not raw.isdigit() or int(raw) == 0:
                return None
            uptime = time.clock_gettime(time.CLOCK_MONOTONIC) - int(raw) / 1e6
            return uptime if uptime >= 0 else None
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError, ValueError):
            return None

    def _network_suppresses_restart(self, status: dict) -> bool:
        """True ONLY when a FRESH sentinel probe reports degraded/offline.

        Fails safe (returns False → allow restart) on: absent network field,
        missing/garbled timestamp, or a STALE probe (dead/stalled sentinel).
        status.json's own top-level freshness is not sufficient — the 60s
        status-writer loop refreshes the file timestamp independently of the
        sentinel, so a dead sentinel + live writer would look fresh forever with
        a frozen network field. We therefore staleness-check the sentinel's OWN
        last_probe_at, so a genuinely wedged server with a healthy network is
        never left unrestarted.
        """
        try:
            from datetime import UTC, datetime

            from genesis.resilience import network_config, network_state

            net = status.get("network")
            if not isinstance(net, dict):
                return False
            if net.get("state") not in ("DEGRADED", "OFFLINE"):
                return False
            age = network_state.probe_age_s(net, datetime.now(UTC))
            # None (absent/garbled) OR negative (a future timestamp from clock
            # skew / bad data) → not a trustworthy fresh probe; fail toward restart.
            if age is None or age < 0:
                return False
            threshold = network_config.structural().staleness_threshold_s
            if age > threshold:
                logger.info(
                    "Network field stale (%.0fs > %ds) — NOT suppressing restart",
                    age, threshold,
                )
                return False
            return True
        except Exception:
            # Any failure in the connectivity check must fail toward restart.
            logger.debug("Network suppression check failed — allowing restart", exc_info=True)
            return False

    def _restart_if_allowed(self, state: dict, *, reason: str) -> WatchdogAction:
        """Shared restart logic: backoff → validation → restart or skip."""
        # A corrupt DB is a durable stop condition, not a crash to retry.  This
        # check precedes failure accounting so a quarantined database cannot
        # consume the restart/flap budget every watchdog tick.
        try:
            quarantined = database_is_quarantined(genesis_db_path())
        except (OSError, RuntimeError):
            # A marker exists and this path cannot be compared with it. That is
            # doubt, and a crash here would skip the check on every tick.
            logger.warning("Quarantine check failed; treating as quarantined", exc_info=True)
            quarantined = True
        if quarantined:
            logger.critical(
                "Database quarantine active — suppressing %s restart until a "
                "verified replacement database is installed",
                reason,
            )
            return WatchdogAction.SKIP

        # Defer restarts while a deploy is running. update.sh intentionally stops
        # genesis-server for its merge/bootstrap/migrate window; a watchdog revival
        # there takes the DB write lock and deadlocks bootstrap's seed (incident
        # IR-2). Return SKIP (not NOTIFY/BACKOFF) BEFORE _record_failure so the
        # deploy window never trips backoff or the max-restart counter. Note: this
        # trusts every deploy phase to either self-bound or not deadlock (the seed,
        # the one proven hang, is separately timeout-bounded in bootstrap.sh).
        if update_in_progress():
            logger.info(
                "Deploy in progress — deferring %s restart until it completes", reason,
            )
            return WatchdogAction.SKIP

        # Down-vs-starved gate: for a genesis-server staleness/zombie restart,
        # consult the OFF-loop liveness probe before restarting. A fresh, high-lag
        # sample means the event loop is STARVED (background work saturating it),
        # not dead — and a restart re-triggers the boot extraction backlog that
        # caused the starvation (the mutual false-positive storm). Suppress the
        # restart (BOUNDED, so a genuinely-stuck loop still recovers) and alert
        # instead. Every ambiguous / dead / wedged verdict falls through to the
        # normal restart path below: suppression requires a POSITIVE starved
        # reading, so a truly-dead server is never left unrestarted. Runs BEFORE
        # _record_failure so a suppressed cycle never trips backoff/flap counters.
        if reason in ("stale_status_restart", "zombie_scheduler") and self._targets_server():
            verdict, detail = self._probe_liveness()
            d = detail or {}
            # "db_busy" shares the starved run's counter and bound: one budget of
            # consecutive suppressed restarts covers both kinds of "slow, not dead".
            if verdict in ("starved", "db_busy"):
                skips = self._coerce_counter(state.get("starved_skips")) + 1
                if skips <= self._liveness_max_starved_skips:
                    state["starved_skips"] = skips
                    if not self._save_state(state):
                        # Same class as the bootstrap-grace persistence gate:
                        # a suppression whose counter did not land is unbounded
                        # on a box with a failing state write. Fall through to
                        # the normal restart path instead of suppressing.
                        logger.error(
                            "Starved suppression NOT granted: skip counter "
                            "could not be persisted — proceeding to normal "
                            "restart logic.",
                        )
                    elif verdict == "db_busy":
                        self._alert_db_busy(reason, d, skips)
                        db = d.get("db") or {}
                        logger.warning(
                            "Liveness probe: server UP, a database statement has run "
                            "%ss (the previous one finished %ss ago) — holding '%s' "
                            "restart (%d/%d); a restart would re-run the startup "
                            "integrity check on the same busy disk.",
                            db.get("busy_s", "?"), db.get("last_done_age_s", "?"),
                            reason, skips, self._liveness_max_starved_skips,
                        )
                        return WatchdogAction.SKIP
                    else:
                        self._alert_starved(reason, d, skips)
                        logger.warning(
                            "Liveness probe: server UP but event loop STARVED "
                            "(lag %sms, sample %ss old, executor=%s) — "
                            "suppressing '%s' restart (%d/%d); a restart would "
                            "re-trigger the starvation. Alerting instead.",
                            d.get("lag_ms", "?"), d.get("sample_age_s", "?"),
                            d.get("executor"), reason, skips,
                            self._liveness_max_starved_skips,
                        )
                        return WatchdogAction.SKIP
                # Past the suppression bound: stop suppressing and proceed to the
                # restart path. Deliberately do NOT reset starved_skips here (that
                # would re-enable suppression next cycle) — it stays pinned so we
                # keep pressing to restart. Flap-damping/backoff below may still
                # defer the actual restart, so this is "proceed", not a guarantee.
                logger.error(
                    "Liveness probe: still %s past the suppression bound "
                    "(%d skips, bound %d) — no longer suppressing; proceeding to the "
                    "restart path (flap-damping/backoff may still defer it).",
                    "busy on the database" if verdict == "db_busy" else "STARVED",
                    skips - 1, self._liveness_max_starved_skips,
                )
                # fall through to restart
            else:
                # Any NON-starved verdict breaks the consecutive-starved run, so
                # reset the counter (it means CONSECUTIVE starved skips) — else a
                # responsive/unknown cycle that lands in a backoff window (no
                # _record_failure) would leave a stale count to accumulate against.
                if verdict == "wedged":
                    logger.error(
                        "Liveness probe: server reachable but loop-health sample is "
                        "STALE (%ss old) — loop fully wedged (awareness/status/"
                        "telegram all dead); restarting.",
                        d.get("sample_age_s", "?"),
                    )
                if state.get("starved_skips"):
                    state["starved_skips"] = 0
                    self._save_state(state)
                # down / unknown / wedged / responsive → normal restart logic below

        # Flap damping: a SLOW recurring same-reason restart (spaced beyond the
        # 120s stabilization window, so consecutive_failures keeps resetting to
        # 0) would otherwise restart forever — restart cannot fix a persistent
        # external cause (the 2026-07 outage flapped zombie_scheduler ~25x/12h).
        # Once >= flap_threshold same-reason restarts land within flap_window,
        # apply an escalating (capped) backoff and surface ONE durable warning
        # instead of silently restarting again. This is a BACKOFF, never a
        # permanent refusal — it self-heals once the window prunes. Rapid crash
        # recovery is unaffected (that trips consecutive_failures/backoff below,
        # within the stabilization window). PR-2 will additionally suppress
        # zombie restarts outright when the connectivity sentinel reports offline.
        now = time.time()
        same_reason = [
            h for h in state.get("restart_history", [])
            if h.get("reason") == reason and now - h.get("ts", 0) <= self._flap_window_s
        ]
        if len(same_reason) >= self._flap_threshold:
            over = len(same_reason) - self._flap_threshold + 1
            flap_backoff = min(self._flap_backoff_max_s, self._backoff_max * (2**over))
            last_ts = max(h["ts"] for h in same_reason)
            if now < last_ts + flap_backoff:
                self._alert_flap(reason, len(same_reason), flap_backoff)
                logger.warning(
                    "Flap damping: %d '%s' restarts within %ds — backing off "
                    "%.0fs (restart cannot fix a recurring same-reason failure)",
                    len(same_reason), reason, self._flap_window_s, flap_backoff,
                )
                return WatchdogAction.BACKOFF

        if state["consecutive_failures"] >= self._max_restarts:
            logger.error(
                "Max restart attempts (%d) reached — refusing to restart. Manual intervention needed.",
                self._max_restarts,
            )
            return WatchdogAction.NOTIFY

        if state["next_attempt_after"] and time.time() < state["next_attempt_after"]:
            wait_remaining = state["next_attempt_after"] - time.time()
            logger.info("In backoff period — %.0fs remaining", wait_remaining)
            return WatchdogAction.BACKOFF

        if self._validate_config:
            issues = self.validate_config()
            if issues:
                for issue in issues:
                    logger.error("Config validation failed: %s", issue)
                self._record_failure(state, reason="config_validation_failed")
                return WatchdogAction.SKIP

        self._record_failure(state, reason=reason)
        return WatchdogAction.RESTART

    def validate_config(self) -> list[str]:
        """Validate critical config files. Returns list of issues (empty = OK).

        NEVER modifies files. Read-only checks only.
        """
        issues = []

        # Check secrets.env exists and has TELEGRAM_BOT_TOKEN
        if not self._secrets_path.exists():
            issues.append(f"Secrets file missing: {self._secrets_path}")
        else:
            try:
                content = self._secrets_path.read_text()
                if "TELEGRAM_BOT_TOKEN" not in content:
                    issues.append("TELEGRAM_BOT_TOKEN not found in secrets.env")
                if "placeholder" in content.lower():
                    token_lines = [
                        line for line in content.splitlines()
                        if "TELEGRAM_BOT_TOKEN" in line and "placeholder" in line.lower()
                    ]
                    if token_lines:
                        issues.append("TELEGRAM_BOT_TOKEN appears to be a placeholder")
            except OSError:
                issues.append(f"Cannot read secrets file: {self._secrets_path}")

        # Check bridge module compiles (no syntax errors)
        try:
            bridge_path = self._find_module_path(self._bridge_module)
            if bridge_path and bridge_path.exists():
                py_compile.compile(str(bridge_path), doraise=True)
            elif bridge_path:
                issues.append(f"Bridge module not found: {bridge_path}")
        except py_compile.PyCompileError as e:
            issues.append(f"Bridge module has syntax error: {e}")

        return issues

    def _is_bridge_active(self) -> bool | None:
        """Check if the target Genesis service is active. Returns None if unknown."""
        self._last_active_state = None
        try:
            result = subprocess.run(
                ["systemctl", "--user", "is-active", self._target_service],
                capture_output=True, text=True, timeout=5, env=systemctl_env(),
            )
            state = result.stdout.strip()
            self._last_active_state = state or None
            return state == "active"
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return None  # Can't determine — don't block on this

    def _unit_starting(self) -> str | None:
        """The target's SubState while systemd runs its FIRST start attempt
        (a start step, NRestarts 0, entered under _STARTING_BOUND_S ago),
        else None. Once systemd has restarted the unit itself (a start that
        times out every time loops through auto-restart and never reaches
        ``failed``), the check falls through and counts it as a failure, so
        the loop still escalates. An explicit restart sets NRestarts back to
        0 (MEASURED); the ``start`` restart_bridge issues joins the job and
        does not."""
        unit = _unit_state(self._target_service)
        if unit is None:
            state = self._load_state()
            if self._last_active_state != "activating":
                if "unverified_activating_since" in state:
                    state.pop("unverified_activating_since", None)
                    self._save_state(state)
                return None
            now = time.time()
            since = state.get("unverified_activating_since")
            if not isinstance(since, (int, float)):
                state["unverified_activating_since"] = now
                if not self._save_state(state):
                    logger.warning(
                        "Detailed state unavailable for %s and activating bound could not be persisted — "
                        "falling through to normal recovery",
                        self._target_service,
                    )
                    return None
                since = now
            try:
                elapsed = now - since
            except OverflowError:
                return None
            if math.isfinite(elapsed) and 0 <= elapsed < _STARTING_BOUND_S:
                return "activating"
            logger.warning(
                "Detailed state unavailable for %s beyond %ss activating bound — "
                "falling through to normal recovery",
                self._target_service,
                _STARTING_BOUND_S,
            )
            return None
        state = self._load_state()
        if "unverified_activating_since" in state:
            state.pop("unverified_activating_since", None)
            self._save_state(state)
        if unit.get("ActiveState") != "activating":
            return None
        if unit.get("SubState") not in _START_STEPS or unit.get("NRestarts") != "0":
            return None
        try:
            since = int(unit["StateChangeTimestampMonotonic"]) / 1e6
        except (KeyError, ValueError):
            return None
        # The same clock as systemd's *TimestampMonotonic (MEASURED).
        return unit.get("SubState", "?") if time.monotonic() - since < _STARTING_BOUND_S else None

    def _bridge_exited_unconfigured(self) -> bool:
        """Check if the target service exited with code 2 (unconfigured — missing secrets.env)."""
        try:
            result = subprocess.run(
                ["systemctl", "--user", "show", "-p", "ExecMainStatus", self._target_service],
                capture_output=True, text=True, timeout=5, env=systemctl_env(),
            )
            return "ExecMainStatus=2" in result.stdout
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return False

    def _check_memory_pressure(self) -> None:
        """Proactive memory check — reclaim page cache if approaching limit.

        Runs every watchdog cycle (300s). Uses anon+kernel memory (non-reclaimable)
        for threshold decisions. Total cgroup usage (memory.current) includes
        reclaimable page cache, which inflates the metric and causes false alarms.
        """
        mem = get_container_anon_memory()
        if mem is None or mem[1] == 0:
            return  # Can't read or no limit set

        anon_kernel, limit = mem
        pct = (anon_kernel / limit) * 100
        if pct >= 90:
            logger.error(
                "Container memory CRITICAL: %.0f%% anon+kernel (%.1f/%.1f GiB) — reclaiming cache",
                pct, anon_kernel / (1024**3), limit / (1024**3),
            )
            reclaim_page_cache("256M")
        elif pct >= 80:
            logger.warning(
                "Container memory HIGH: %.0f%% anon+kernel (%.1f/%.1f GiB) — reclaiming cache",
                pct, anon_kernel / (1024**3), limit / (1024**3),
            )
            reclaim_page_cache("128M")

    def _check_io_pressure(self) -> None:
        """Check container I/O pressure via PSI.

        Reads /sys/fs/cgroup/io.pressure (container-scoped). When full
        avg10 exceeds 25%, the container is experiencing significant I/O
        stalls — log a warning. This is the leading indicator for the
        page cache thrashing cascade that caused the 2026-05-25 incident.
        """
        psi_path = Path("/sys/fs/cgroup/io.pressure")
        try:
            content = psi_path.read_text()
        except OSError:
            return  # PSI not available — skip silently

        for line in content.splitlines():
            if not line.startswith("full"):
                continue
            for part in line.split():
                if part.startswith("avg10="):
                    try:
                        avg10 = float(part.split("=")[1])
                    except (ValueError, IndexError):
                        break
                    if avg10 > 50:
                        logger.error(
                            "I/O pressure CRITICAL: full avg10=%.1f%% — "
                            "container approaching freeze",
                            avg10,
                        )
                    elif avg10 > 25:
                        logger.warning(
                            "I/O pressure elevated: full avg10=%.1f%%",
                            avg10,
                        )
                    if avg10 > 25:
                        self._log_io_culprits(avg10)
                    break

    def _log_io_culprits(self, avg10: float) -> None:
        """Log the processes doing I/O during a stall: identity AT the event.

        The pressure line says THAT the container stalled; this line says who
        was doing I/O in it. Top processes by current I/O rate over a 1 s sample,
        each with its systemd unit and, when it runs under a Claude Code session,
        that session's ``claude`` pid (which ``cc_sessions.pid`` resolves).

        The summed rate of every readable process is the denominator: a stall
        with a small in-container total was caused by something this watchdog
        cannot see (the host, a neighbouring container, a process owned by
        another user, or I/O that byte counters miss such as fsync storms and
        swap). Command lines are deliberately not logged: argv can carry a
        credential.
        """
        try:
            from genesis.util.proc_io import claude_ancestor, rank_by_io_rate, systemd_unit

            def _pids() -> list[int]:
                return [int(d) for d in os.listdir("/proc") if d.isdigit()]

            pids = _pids()
            rates, readable, total, churn = rank_by_io_rate(
                pids,
                top_n=_IO_CULPRIT_TOP_N,
                sample_interval_s=_IO_CULPRIT_SAMPLE_S,
                pid_source=_pids,
            )
            parts = []
            for r in rates:
                if r["total_rate"] <= 0:
                    continue
                session = "" if r["comm"] == "claude" else (
                    f" <-claude[{c}]" if (c := claude_ancestor(r["pid"])) else ""
                )
                parts.append(
                    f"{r['comm']}[{r['pid']}] {systemd_unit(r['pid']) or '?'}{session} "
                    f"r={_rate(r['read_rate'])} w={_rate(r['write_rate'])}"
                )
            missed = (
                f"; {churn['exited']} exited during the sample, their I/O not counted"
                if churn["exited"]
                else ""
            )
            logger.warning(
                "I/O pressure: top I/O processes (full avg10=%.1f%%; this container's "
                "readable processes only, %d of %d readable, %d started mid-sample, "
                "total %s%s): %s",
                avg10,
                readable,
                len(pids),
                churn["started"],
                _rate(total),
                missed,
                "; ".join(parts)
                if parts
                # Two reads only: a process that started and exited between
                # them is in neither list, so "none did I/O" is never provable.
                else (
                    "none of the measured processes did I/O (one that started and "
                    "exited inside the sample is not visible)"
                ),
            )
        except Exception:
            logger.warning("I/O culprit sample failed", exc_info=True)

    def _record_check(self) -> None:
        """Record that the watchdog ran (even on SKIP). Enables staleness detection."""
        state = self._load_state()
        state["last_check_at"] = datetime.now(UTC).isoformat()
        self._save_state(state)

    def _read_status(self) -> dict | None:
        if not self._status_path.exists():
            return None
        try:
            return json.loads(self._status_path.read_text())
        except (json.JSONDecodeError, OSError):
            logger.error("Failed to read status file at %s", self._status_path, exc_info=True)
            return None

    @staticmethod
    def _check_scheduler_heartbeats(
        status: dict,
        *,
        threshold_s: int = 900,  # 15 min — surplus dispatches every 5m, awareness ticks every 5m
    ) -> list[str]:
        """Check scheduler_heartbeats in status.json for zombie schedulers.

        Returns list of stale scheduler names (empty = healthy).
        """
        heartbeats = status.get("scheduler_heartbeats")
        if not heartbeats:
            return []  # No heartbeat data yet — don't alarm

        now = datetime.now(UTC)
        stale: list[str] = []
        for name, ts_str in heartbeats.items():
            try:
                ts = datetime.fromisoformat(ts_str)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
                age_s = (now - ts).total_seconds()
                if age_s > threshold_s:
                    stale.append(f"{name} ({int(age_s)}s stale)")
            except (ValueError, TypeError):
                pass
        return stale

    @staticmethod
    def _compute_staleness(status: dict) -> float | None:
        ts = status.get("timestamp")
        if not ts:
            return None
        try:
            written = datetime.fromisoformat(ts)
            if written.tzinfo is None:
                written = written.replace(tzinfo=UTC)
            return (datetime.now(UTC) - written).total_seconds()
        except (ValueError, TypeError):
            return None

    def _load_state(self) -> dict:
        if self._state_path.exists():
            try:
                loaded = json.loads(self._state_path.read_text())
            except (json.JSONDecodeError, OSError):
                loaded = None
            # Valid JSON that is not an object (a list, a bare string, a
            # number) has no `.get`, so every normaliser and reader below
            # would raise AttributeError. Treat it like unreadable state.
            if isinstance(loaded, dict):
                return self._normalise_numeric_fields(
                    self._normalise_legacy_reasons(loaded),
                )
        return {"consecutive_failures": 0, "next_attempt_after": None, "last_reason": None, "last_restart_at": None, "last_check_at": None, "restart_history": []}

    @staticmethod
    def _coerce_counter(value: Any) -> int:
        """A persisted counter as a usable non-negative int; 0 for anything else.

        The suppression paths do arithmetic on these (``int(x) + 1``,
        ``x += 1``), so a state file carrying null, a string, a dict or a
        negative — corruption, a partial write, a hand-edit — otherwise takes
        the oneshot down with TypeError/ValueError/KeyError on every check
        instead of returning an action. Booleans are rejected explicitly: bool
        is a subclass of int, but True is not a count. Resetting corruption to
        0 re-grants a budget, which is the conservative direction (suppress,
        bounded) rather than restart-storm, and it is self-limiting — the next
        successful save rewrites the field as a real int.
        """
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0
        if value != value or value in (float("inf"), float("-inf")):  # NaN / inf
            return 0
        return max(0, int(value))

    @staticmethod
    def _coerce_epoch(value: Any) -> float | None:
        """A persisted epoch/deadline as a float, or None for anything unusable.

        ``next_attempt_after`` and ``last_restart_at`` are fed straight into
        ``time.time() < x`` / ``time.time() - x``, which raise TypeError on a
        string, a container or None-with-arithmetic. None is the field's own
        "unset" value, so degrading to it is the correct failure mode: the
        backoff/cooldown simply does not apply this cycle, and the next
        decision writes a real timestamp.
        """
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if value != value or value in (float("inf"), float("-inf")):  # NaN / inf
            return None
        return float(value)

    @classmethod
    def _normalise_numeric_fields(cls, state: dict) -> dict:
        """Coerce every numeric field at the ONE load boundary, in place.

        Same rationale as ``_normalise_legacy_reasons`` above: state enters the
        checker through a single path, so hardening here is what keeps each
        individual reader from having to remember the guard (and keeps a future
        reader from reintroducing the crash). ``_record_check`` then writes the
        cleaned values back, so corruption does not survive a tick.

        The set is derived from the readers, not guessed: every field that
        ``check()``/``_restart_if_allowed`` index with ``state[...]`` or do
        arithmetic on. ``consecutive_failures`` and ``next_attempt_after`` are
        materialised UNCONDITIONALLY because three readers subscript them
        directly (watchdog.py:561, :568-569, :883) and would raise KeyError on a
        state file that merely omits them — MEASURED, not hypothesised.
        """
        for key in ("starved_skips", "bootstrap_grace_skips"):
            if key in state:
                state[key] = cls._coerce_counter(state[key])
        state["consecutive_failures"] = cls._coerce_counter(
            state.get("consecutive_failures"),
        )
        state["next_attempt_after"] = cls._coerce_epoch(state.get("next_attempt_after"))
        if "last_restart_at" in state:
            state["last_restart_at"] = cls._coerce_epoch(state["last_restart_at"])
        return state

    @staticmethod
    def _normalise_legacy_reasons(state: dict) -> dict:
        """Rewrite reason strings persisted under a previous name, in place.

        Covers both surfaces that carry one: every `restart_history` entry (which
        the flap window matches by equality) and `last_reason` (which the
        dashboard's degraded card renders). Without the second, an operator keeps
        seeing the retired label until the next restart decision writes over it.

        It also DROPS entries the rest of the class cannot read. Three separate
        sites filter `restart_history` with ``h.get("reason")`` and
        ``now - h.get("ts", 0)``, so a persisted entry that is not a dict, or
        whose timestamp is not a number, takes the watchdog down with an
        AttributeError or a TypeError — MEASURED on both shapes. Skipping such an
        entry here (the previous behaviour) left it in the list for those three
        readers to trip over.

        Filtering at this ONE load path is deliberate: it is the only way state
        enters the checker, so the three readers cannot each forget the guard.
        The alternative — teaching every filter to skip malformed entries — is a
        convention three call sites have to remember, and a fourth reader would
        reintroduce the crash.

        Valid unrelated entries are kept: a malformed neighbour must not discard
        real flap history, or a corrupt write would silently reset the damping
        that stops a restart loop.
        """
        history = state.get("restart_history") or []
        if isinstance(history, list):
            latest_ts = time.time() + _FUTURE_TS_SLACK_S
            kept = []
            for entry in history:
                if not isinstance(entry, dict):
                    continue
                ts = entry.get("ts", 0)
                # bool is a subclass of int; a True timestamp is not a time.
                if isinstance(ts, bool) or not isinstance(ts, (int, float)):
                    continue
                # A number can still break the readers: JSON round-trips
                # Infinity (an infinite flap deadline, so BACKOFF forever) and
                # integers too large for a float (`now - ts` raises
                # OverflowError). math.isfinite raises on the latter.
                try:
                    if not math.isfinite(ts):
                        continue
                except OverflowError:
                    continue
                # A finite timestamp in the future is just as unreadable: the
                # flap window would count it forever (see _FUTURE_TS_SLACK_S).
                if ts > latest_ts:
                    continue
                reason = entry.get("reason")
                if isinstance(reason, str) and reason in _LEGACY_REASONS:
                    entry["reason"] = _LEGACY_REASONS[reason]
                kept.append(entry)
            state["restart_history"] = kept
        else:
            # Not even a list — the shape below it cannot be trusted either.
            state["restart_history"] = []
        last_reason = state.get("last_reason")
        if isinstance(last_reason, str) and last_reason in _LEGACY_REASONS:
            state["last_reason"] = _LEGACY_REASONS[last_reason]
        return state

    def _save_state(self, state: dict) -> bool:
        """Persist state; True only when the write actually landed.

        The return value is load-bearing for the bounded suppressions (bootstrap
        grace, starved skips): a suppression whose counter did not persist is
        unbounded on a box with a failing state write (disk-full, permissions —
        each oneshot invocation would reload the old count and re-grant the same
        slot forever), so callers grant a skip only on True.
        """
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(json.dumps(state))
            return True
        except OSError:
            logger.error("Failed to save watchdog state to %s", self._state_path, exc_info=True)
            return False

    def _record_failure(self, state: dict, *, reason: str) -> None:
        now = time.time()
        state["consecutive_failures"] += 1
        state["last_reason"] = reason
        state["last_restart_at"] = now
        # An actual restart ends the current run of suppressed-starved cycles —
        # the counter tracks CONSECUTIVE starved skips, so reset it here (a
        # healthy reset via _reset_state also clears it by writing a fresh dict).
        state["starved_skips"] = 0
        # Rolling per-reason restart history for flap damping. Recorded on
        # every actual restart decision (never on a backoff-skip), pruned to
        # the flap window. Deliberately survives _reset_state so SLOW
        # recurrences (spaced beyond the 120s stabilization window, which
        # resets consecutive_failures to 0) are still counted — the hole that
        # let the 2026-07 outage flap ~25x/12h.
        history = [
            h for h in state.get("restart_history", [])
            if now - h.get("ts", 0) <= self._flap_window_s
        ]
        history.append({"ts": now, "reason": reason})
        state["restart_history"] = history
        # Exponential backoff: initial * 2^(failures-1), capped
        backoff = min(
            self._backoff_initial * (2 ** (state["consecutive_failures"] - 1)),
            self._backoff_max,
        )
        state["next_attempt_after"] = now + backoff
        self._save_state(state)

    def _alert_flap(self, reason: str, count: int, backoff_s: float) -> None:
        """Surface ONE durable warning that the watchdog is flap-damping a
        recurring same-reason restart. Routed through the alert queue (drained
        to the owner by the awareness tick) because the oneshot watchdog has no
        outreach pipeline; the dedupe_key collapses repeats to a single live
        entry per reason. Best-effort — never raises."""
        try:
            from genesis.env import alert_queue_root
            from genesis.guardian.alert.queue import enqueue_alert

            enqueue_alert(
                alert_queue_root(),
                severity="warning",
                source="watchdog",
                title="Watchdog flap-damping repeated restarts",
                body=(
                    f"{count} '{reason}' restarts within {self._flap_window_s}s — "
                    f"backing off {backoff_s:.0f}s. Restart cannot fix a recurring "
                    f"same-reason failure; investigate the root cause "
                    f"(e.g. connectivity loss or a crash loop)."
                ),
                dedupe_key=f"watchdog:flap:{reason}",
            )
        except Exception:
            logger.debug("flap alert enqueue failed", exc_info=True)

    def _targets_server(self) -> bool:
        """True when this watchdog monitors genesis-server (not the legacy relay).

        The liveness probe reflects the SERVER process's event loop; consulting it
        for a relay-only legacy install would be meaningless, so the down-vs-starved
        gate only engages when genesis-server is the target.
        """
        return "genesis-server" in self._target_service

    def _probe_liveness(self) -> tuple[str, dict | None]:
        """Classify the server's loop health via the OFF-loop sync probe.

        Returns ``(verdict, loop_block)``. Verdicts:
          - ``"down"``       — connection refused (nothing listening on the port)
          - ``"unknown"``    — timeout / non-200 / unparseable / no loop sample
          - ``"wedged"``     — 200 but the loop-health sample is STALE (sampler stopped)
          - ``"starved"``    — 200, fresh sample, lag at/over the suppress threshold
          - ``"db_busy"``    — 200, fresh sample, low lag, but a statement has held
            the shared database connection for ``liveness_db_busy_s`` or more,
            and the statement before it finished within
            ``liveness_db_progress_s``: slow on its disk, not dead
          - ``"responsive"`` — 200, fresh sample, low lag

        Fail-closed: every ambiguous outcome is ``"unknown"``, which the caller
        treats as "restart still allowed" — suppression requires a POSITIVE
        ``"starved"`` reading. Never raises. Uses stdlib ``urllib`` (the watchdog
        is a minimal oneshot; no httpx dependency). The 3s timeout bounds only a
        hung TCP connect — the sync route reads memory and answers in milliseconds
        even under full loop starvation, so this is not a speculative work-timeout.
        """
        import urllib.error
        import urllib.request

        try:
            req = urllib.request.Request(self._liveness_url, method="GET")  # noqa: S310
            # Loopback probe must NEVER traverse a proxy: an inherited http_proxy
            # without a 127.0.0.1 no_proxy entry would route this LOCAL health check
            # to the proxy — a proxy error → 'unknown' (blind restart returns), or a
            # proxy-forged 200 → a WRONG 'starved' suppression of a needed restart.
            # Mirror the proactive hook's trust_env=False with a proxy-free opener.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=3.0) as resp:
                if resp.status != 200:
                    return "unknown", None
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.URLError as exc:
            # Connection refused (port not listening) is the unambiguous DOWN
            # signal; everything else here (timeout, DNS, HTTP error) is unknown.
            if isinstance(getattr(exc, "reason", None), ConnectionRefusedError):
                return "down", None
            return "unknown", None
        except (TimeoutError, OSError, ValueError):
            # ValueError = JSON parse failure; TimeoutError/OSError = socket-level
            # failures not wrapped in URLError. All ambiguous → unknown.
            return "unknown", None

        loop_block = body.get("loop") if isinstance(body, dict) else None
        if not isinstance(loop_block, dict):
            return "unknown", None
        age = loop_block.get("sample_age_s")
        lag = loop_block.get("lag_ms")
        if not isinstance(age, (int, float)) or not isinstance(lag, (int, float)):
            return "unknown", loop_block
        if age > self._liveness_sample_stale_s:
            return "wedged", loop_block
        # Honor the CONFIGURED suppression floor only — do NOT also suppress on the
        # sampler's independent warn-level `lagging` flag (default 250ms), which is
        # below the 1000ms floor: suppressing there would contradict autonomy.yaml
        # and hold back a restart on a merely-mildly-laggy server (bias to restart).
        if lag >= self._liveness_lag_suppress_ms:
            return "starved", loop_block
        db_block = body.get("db")
        if self._db_busy_and_progressing(db_block):
            return "db_busy", {**loop_block, "db": db_block}
        return "responsive", loop_block

    def _db_busy_and_progressing(self, db_block: object) -> bool:
        """A statement holds the connection now, AND the one before it finished
        recently.

        While a statement holds the serialized connection nothing else finishes
        on it, so ``last_done_age_s`` is at least ``busy_s``: the second half
        means the long statement began within ``liveness_db_progress_s`` of the
        previous completion, so a statement that never ends stops holding the
        restart once that window passes. The first half is needed too: the
        Guardian's own health probe completes quick statements every minute, so
        "something finished recently" alone is true of a server whose scheduler
        is dead and whose database is idle. Missing, malformed or boolean fields
        read as not busy, which leaves the restart allowed.
        """
        if not isinstance(db_block, dict):
            return False
        busy = db_block.get("busy_s")
        done_age = db_block.get("last_done_age_s")
        for value in (busy, done_age):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return False
        return busy >= self._liveness_db_busy_s and done_age < self._liveness_db_progress_s

    def _alert_grace_exhausted(self, service_uptime: float, skips: int) -> None:
        """Surface ONE durable alert that the bootstrap grace ran out — the
        target keeps presenting a young uptime without ever writing a fresh
        status file, the signature of a restart loop. Same queue + dedupe
        mechanism as ``_alert_starved``. Best-effort — never raises."""
        try:
            from genesis.env import alert_queue_root
            from genesis.guardian.alert.queue import enqueue_alert

            enqueue_alert(
                alert_queue_root(),
                severity="warning",
                source="watchdog",
                title="Watchdog bootstrap grace exhausted — possible restart loop",
                body=(
                    f"{self._target_service} has consumed all "
                    f"{skips}/{self._max_bootstrap_grace_skips} bootstrap-grace "
                    f"skips: its unit uptime keeps reading young "
                    f"({service_uptime:.0f}s) while the status file stays stale, "
                    "which means it keeps (re)starting without ever finishing "
                    "bootstrap. The watchdog has resumed normal stale-restart "
                    "handling. Check the service journal for the crash cause."
                ),
                dedupe_key="watchdog:bootstrap-grace-exhausted",
            )
        except Exception:
            logger.debug("Failed to enqueue grace-exhausted alert", exc_info=True)

    def _alert_starved(self, reason: str, detail: dict, count: int) -> None:
        """Surface ONE durable alert that a restart was suppressed because the
        server is up-but-starved. Same queue + dedupe mechanism as ``_alert_flap``
        (the oneshot watchdog has no outreach pipeline); the awareness tick drains
        it to the owner. Best-effort — never raises."""
        try:
            from genesis.env import alert_queue_root
            from genesis.guardian.alert.queue import enqueue_alert

            enqueue_alert(
                alert_queue_root(),
                severity="warning",
                source="watchdog",
                title="Watchdog suppressed restart — server starved, not down",
                body=(
                    f"'{reason}' restart suppressed ({count}/"
                    f"{self._liveness_max_starved_skips}): the liveness probe reports "
                    f"the server UP but its event loop starved (lag "
                    f"{detail.get('lag_ms', '?')}ms, sample "
                    f"{detail.get('sample_age_s', '?')}s old, executor "
                    f"{detail.get('executor')}). Restarting would re-trigger the boot "
                    f"backlog that caused the starvation. Investigate loop/executor "
                    f"load; the watchdog restarts anyway if it does not clear."
                ),
                dedupe_key="watchdog:starved",
            )
        except Exception:
            logger.debug("starved alert enqueue failed", exc_info=True)

    def _alert_db_busy(self, reason: str, detail: dict, count: int) -> None:
        """One durable alert that a restart was held because the server is busy
        on its database, not down. Same queue and dedupe as ``_alert_starved``.
        Best-effort — never raises."""
        try:
            from genesis.env import alert_queue_root
            from genesis.guardian.alert.queue import enqueue_alert

            db = detail.get("db") or {}
            enqueue_alert(
                alert_queue_root(),
                severity="warning",
                source="watchdog",
                title="Watchdog held a restart — database busy, not down",
                body=(
                    f"'{reason}' restart held ({count}/"
                    f"{self._liveness_max_starved_skips}): the server is up and a "
                    f"database statement has been running {db.get('busy_s', '?')}s "
                    f"(the one before it finished {db.get('last_done_age_s', '?')}s ago). "
                    f"A restart would re-run the startup integrity check on the same busy "
                    f"disk. The hold lifts by itself if no statement finishes for "
                    f"{self._liveness_db_progress_s:g}s, and the watchdog restarts anyway "
                    f"once its bound is reached."
                ),
                dedupe_key="watchdog:db_busy",
            )
        except Exception:
            logger.debug("db_busy alert enqueue failed", exc_info=True)

    def _reset_state(self) -> None:
        if not self._state_path.exists():
            return

        # Stabilization cooldown: don't reset failure counter if a restart
        # was attempted recently.  This prevents the counter from bouncing
        # back to 0 when a service briefly appears healthy right after
        # restart but crashes again within the cooldown window.
        # Via the hardened loader (not a raw json.loads) so the arithmetic
        # below cannot trip over a corrupt/foreign-typed last_restart_at.
        state = self._load_state()

        last_restart_at = state.get("last_restart_at")
        if last_restart_at is not None:
            elapsed = time.time() - last_restart_at
            if elapsed < self._stabilization_s:
                logger.debug(
                    "Skipping failure counter reset — last restart %.0fs ago (cooldown %ds)",
                    elapsed,
                    self._stabilization_s,
                )
                # Still update last_check_at
                state["last_check_at"] = datetime.now(UTC).isoformat()
                try:
                    self._state_path.write_text(json.dumps(state))
                except OSError:
                    logger.error("Failed to save watchdog state", exc_info=True)
                return

        # Preserve the rolling restart history (pruned) across a healthy reset
        # — wiping it here is exactly what let slow recurrences dodge damping.
        now = time.time()
        history = [
            h for h in state.get("restart_history", [])
            if now - h.get("ts", 0) <= self._flap_window_s
        ]
        try:
            self._state_path.write_text(
                json.dumps({
                    "consecutive_failures": 0,
                    "next_attempt_after": None,
                    "last_reason": None,
                    "last_restart_at": None,
                    "last_check_at": datetime.now(UTC).isoformat(),
                    "restart_history": history,
                })
            )
        except OSError:
            logger.error("Failed to save watchdog state", exc_info=True)

    @staticmethod
    def _find_module_path(module_name: str) -> Path | None:
        """Convert dotted module name to file path."""
        spec = importlib.util.find_spec(module_name)
        if spec and spec.origin and spec.origin not in {"built-in", "frozen"}:
            return Path(spec.origin)

        parts = module_name.split(".")
        # Try src/ layout first
        candidate = Path("src") / Path(*parts)
        for suffix in (".py", "/__init__.py"):
            p = candidate.parent / (candidate.name + suffix) if suffix == ".py" else candidate / "__init__.py"
            if p.exists():
                return p
        # Direct layout
        candidate2 = Path(*parts)
        for suffix in (".py", "/__init__.py"):
            p = candidate2.parent / (candidate2.name + suffix) if suffix == ".py" else candidate2 / "__init__.py"
            if p.exists():
                return p
        return Path("src") / Path(*parts).with_suffix(".py")


# Reclaim-cooldown state is persisted to this sidecar rather than an in-process
# global: the watchdog runs as a systemd *oneshot* (a fresh process every timer
# fire), so a module global would reset to 0.0 each run and the cooldown would
# never actually gate — letting reclaims fire back-to-back during memory pressure,
# the exact I/O storm the cooldown exists to prevent (incident 2026-03-16).
_RECLAIM_STATE_PATH = Path("~/.genesis/watchdog_reclaim.json").expanduser()


def _load_last_reclaim() -> float:
    """Epoch seconds of the last successful page-cache reclaim, persisted across
    the watchdog's oneshot runs. Returns 0.0 when absent/unreadable (fail-open:
    "never reclaimed" ⇒ a reclaim is allowed)."""
    try:
        return float(json.loads(_RECLAIM_STATE_PATH.read_text())["last_reclaim_at"])
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return 0.0


def _save_last_reclaim(ts: float) -> None:
    """Persist the last-reclaim time so the cooldown survives the next oneshot run."""
    try:
        _RECLAIM_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _RECLAIM_STATE_PATH.write_text(json.dumps({"last_reclaim_at": ts}))
    except OSError:
        logger.warning("Failed to persist reclaim cooldown to %s", _RECLAIM_STATE_PATH)


def reclaim_page_cache(target_bytes: str = "128M") -> bool:
    """Reclaim file-backed page cache via cgroup v2 memory.reclaim.

    Uses the user-owned cgroup path (no sudo needed). Small, guarded
    increments only — large reclaims (>256M) cause I/O storms in
    I/O-limited containers because evicted active pages are immediately
    re-faulted from disk, saturating the cgroup I/O budget and creating
    a death spiral (incident 2026-03-16).

    The 5-min cooldown is persisted (``_RECLAIM_STATE_PATH``) so it holds
    across the watchdog's oneshot process boundary, not just within one run.
    """
    # Wall-clock time.time() (not monotonic): the value is persisted and compared
    # across the oneshot's separate processes, where a monotonic reference resets.
    now = time.time()
    last_reclaim = _load_last_reclaim()

    # Cooldown: don't reclaim more than once per 5 minutes. Repeated
    # reclaims cause I/O storms in I/O-limited containers (incident 2026-03-16).
    # The `0 <=` lower bound treats a *future* persisted timestamp (pre-NTP boot
    # clock skew) or a backward clock jump as expired, so it self-heals in one
    # cycle instead of wedging reclaim off until wall-clock catches up.
    _RECLAIM_COOLDOWN_S = 300.0
    elapsed = now - last_reclaim
    if 0 <= elapsed < _RECLAIM_COOLDOWN_S:
        logger.debug("Skipping reclaim — cooldown %.0fs remaining", _RECLAIM_COOLDOWN_S - elapsed)
        return False

    # Cap at 256M: small reclaims let the kernel LRU pick inactive pages
    # instead of evicting the active working set
    allowed = {"64M", "128M", "256M"}
    if target_bytes not in allowed:
        logger.warning(
            "Capping reclaim target from %s to 256M (max safe size)", target_bytes,
        )
        target_bytes = "256M"

    # Use the user-owned cgroup path — writable without sudo.
    # The user.slice/memory.reclaim path requires root (--w------- root),
    # but the user@1000.service path is owned by ubuntu (incident 2026-04-08).
    reclaim_path = Path(
        "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/memory.reclaim"
    )
    if not reclaim_path.exists():
        logger.warning("memory.reclaim not available — skipping page cache reclaim")
        return False

    try:
        reclaim_path.write_text(target_bytes)
        _save_last_reclaim(now)
        logger.info("Page cache reclaim succeeded (requested %s)", target_bytes)
        return True
    except OSError as exc:
        logger.warning("Page cache reclaim failed: %s", exc)
        return False


def get_container_memory() -> tuple[int, int] | None:
    """Read container cgroup memory usage and limit.

    Returns (current_bytes, max_bytes) or None if unavailable.
    """
    try:
        current = int(Path("/sys/fs/cgroup/memory.current").read_text().strip())
        max_raw = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        max_bytes = int(max_raw) if max_raw != "max" else 0
        return current, max_bytes
    except (OSError, ValueError):
        return None


def get_container_anon_memory() -> tuple[int, int] | None:
    """Read non-reclaimable container memory (anon + kernel) and limit.

    Unlike ``get_container_memory()`` which reads ``memory.current`` (includes
    reclaimable page cache), this reads ``memory.stat`` for anon + kernel
    bytes — the memory that actually matters for OOM risk.

    Returns (anon_plus_kernel_bytes, max_bytes) or None if unavailable.
    """
    try:
        stats: dict[str, int] = {}
        with open("/sys/fs/cgroup/memory.stat") as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2 and parts[0] in ("anon", "kernel"):
                    stats[parts[0]] = int(parts[1])
        if not stats:
            return None
        anon_kernel = stats.get("anon", 0) + stats.get("kernel", 0)
        max_raw = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        max_bytes = int(max_raw) if max_raw != "max" else 0
        return anon_kernel, max_bytes
    except (OSError, ValueError):
        return None


def _wait_until_active(
    service: str, *, timeout_s: int = 60, poll_interval_s: float = 2.0,
) -> bool:
    """Poll ``systemctl --user is-active`` until *service* is active or timeout.

    Mirrors WatchdogChecker._is_bridge_active's probe. Used to confirm the
    true post-restart state instead of trusting the restart client's exit.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            result = subprocess.run(
                ["systemctl", "--user", "is-active", service],
                capture_output=True, text=True, timeout=5, env=systemctl_env(),
            )
            if result.stdout.strip() == "active":
                return True
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            pass
        time.sleep(poll_interval_s)
    return False


#: Longer than one whole start of the server unit: TimeoutStopSec 90 +
#: TimeoutStartSec 90 + RestartSec 10. SubState changes reset the clock.
_STARTING_BOUND_S = 300
_START_STEPS = ("start-pre", "start", "start-post")


def _active_state(service: str) -> str | None:
    """Return the trimmed ``systemctl --user is-active`` output, or None on error."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "is-active", service],
            capture_output=True, text=True, timeout=5, env=systemctl_env(),
        )
        return result.stdout.strip() or None
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, AttributeError, TypeError):
        return None


def _unit_state(service: str) -> dict[str, str] | None:
    """ActiveState, SubState, NRestarts, StateChangeTimestampMonotonic,
    InvocationID and MainPID of *service*, or None when systemctl cannot be read
    (AttributeError and TypeError: a test double's stdout that is not text)."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", service, "-p", "ActiveState", "-p", "SubState",
             "-p", "NRestarts", "-p", "StateChangeTimestampMonotonic",
             "-p", "InvocationID", "-p", "MainPID"],
            capture_output=True, text=True, timeout=5, env=systemctl_env(),
        )
        lines = result.stdout.splitlines()
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, AttributeError, TypeError):
        return None
    return dict(ln.split("=", 1) for ln in lines if "=" in ln) or None


def restart_bridge(service: str = "genesis-server.service", *, timeout_s: int = 120) -> int:
    """Restart the specified Genesis service via systemctl. Returns exit code.

    Returns 0 if the service is confirmed active after the restart, 1 if not,
    -2 if systemctl is missing.

    Verifies the *actual* service state rather than trusting the systemctl
    client's exit. A graceful genesis-server restart's stop phase is bounded
    by systemd's ~90s TimeoutStopSec; under load it can exceed a short client
    timeout, but killing the client does NOT abort the systemd restart job —
    systemd completes it independently. So on a slow/timed-out client we poll
    is-active before declaring failure, instead of returning a spurious error
    (which previously left the watchdog unit `failed` after a successful
    restart). ``timeout_s`` (default 120s) clears systemd's stop bound with
    margin while still bounding a genuinely hung systemctl — important because
    the watchdog timer cannot overlap oneshot runs.

    Defaults to genesis-server.service (the main service). The sole runtime
    caller passes checker.target_service explicitly, so the default is only a
    safety net — never the deprecated relay unit. (Name kept for call-site
    stability; it acts on ``service``, the auto-detected target.)
    """
    # A unit that is not active is STARTED: a start joins a start job already
    # running (the boot repair in its start step) and never stops it, waits for
    # an auto-restart's own timer, and on a failed or inactive unit does what a
    # restart would. A restart would SIGTERM that step (MEASURED, #3492 D2a-2).
    unit = _unit_state(service)
    state = unit.get("ActiveState") if unit is not None else _active_state(service)
    verb = "start" if state in ("activating", "inactive", "failed") else "restart"
    logger.info("Restarting %s via systemctl %s...", service, verb)
    try:
        result = subprocess.run(
            ["systemctl", "--user", verb, service],
            capture_output=True, text=True, timeout=timeout_s, env=systemctl_env(),
        )
        if result.returncode == 0:
            logger.info("%s %s command succeeded", service, verb)
            return 0
        logger.error("%s restart returned %d: %s — verifying actual state",
                     service, result.returncode, result.stderr)
    except subprocess.TimeoutExpired:
        # Client exceeded the budget; systemd finishes the restart job
        # independently. Verify rather than assume failure.
        logger.warning(
            "%s restart client exceeded %ds — verifying actual service state "
            "(systemd completes the restart independently of the client)",
            service, timeout_s,
        )
    except FileNotFoundError:
        logger.error("systemctl not found — cannot restart %s", service)
        return -2

    if _wait_until_active(service):
        logger.info("%s confirmed active after restart", service)
        return 0
    logger.error("%s not active after restart attempt", service)
    return 1

