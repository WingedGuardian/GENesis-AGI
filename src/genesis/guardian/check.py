"""Main check logic — HOST-SIDE. The core Guardian flow per timer invocation.

Flow:
  1. Load config + state from disk
  2. Collect health signals (parallel, <10s)
  3. Feed snapshot to state machine
  4. Act based on state (see below)
  5. Save state, exit

State actions:
  HEALTHY        → write heartbeat, prune snapshots if due, exit
  SIGNAL_DROPPED → log, save state, exit (next tick rechecks)
  CONFIRMING     → recheck loop until confirmed or recovered
  SURVEYING      → collect diagnostics, run CC diagnosis
  CONFIRMED_DEAD → request approval, execute recovery
  RECOVERED      → verify (handled by state machine on next tick)
  PAUSED         → log, exit (infrastructure checks in state machine)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from html import escape as html_escape
from pathlib import Path

from genesis.guardian import capacity_pressure, live_drop
from genesis.guardian.alert.base import Alert, AlertSeverity
from genesis.guardian.alert.dispatcher import AlertDispatcher
from genesis.guardian.alert.telegram import (
    CONFLICT_SENTINEL,
    STALE_SENTINEL,
    TelegramAlertChannel,
    _cut,
    _utf16_units,
)
from genesis.guardian.collector import collect_diagnostics
from genesis.guardian.config import GuardianConfig, load_config, load_secrets
from genesis.guardian.deletion_window import resolve_window, still_open
from genesis.guardian.diagnosis import DiagnosisEngine
from genesis.guardian.diagnosis_writer import write_diagnosis_result
from genesis.guardian.dialogue import DialogueStatus, build_request, send_dialogue
from genesis.guardian.health_signals import check_pause_state, collect_all_signals, reread_failed
from genesis.guardian.pool import (
    _TIER_RANK as _POOL_TIER_RANK,
)
from genesis.guardian.pool import (
    TIER_CRIT,
    TIER_OK,
    AlertDecision,
    decide_alert,
    exit_margin_points,
    measure_storage_pool,
    pool_axis_tiers,
    worst_of,
    worst_tier,
)
from genesis.guardian.recovery import RecoveryEngine
from genesis.guardian.snapshots import SnapshotManager
from genesis.guardian.state_machine import (
    ConfirmationStateMachine,
    GuardianState,
    _usable,
)

# genesis.util is import-safe on the host (stdlib-only chain); genesis.observability
# is NOT — its package __init__ pulls aiohttp/aiosqlite, which the Guardian venv
# does not carry. See genesis/util/host_boot.py.
from genesis.util.host_boot import read_boot_id

logger = logging.getLogger(__name__)

_STARTED_AT = datetime.now(UTC)

# Host-local stamps carry their UTC offset, so a line stays unambiguous when
# the gateway's set-timezone verb moves the host clock off UTC.
_LOG_DATEFMT = "%Y-%m-%dT%H:%M:%S%z"


def _setup_logging() -> None:
    """Configure logging for Guardian — journald + persistent file.

    File log survives host reboots and journald rotation. Critical for
    post-mortem analysis (incident 2026-04-08: CC failure evidence lost).
    """
    import sys
    from logging.handlers import RotatingFileHandler
    from pathlib import Path

    log_format = "%(asctime)s [guardian] %(levelname)s %(name)s: %(message)s"
    datefmt = _LOG_DATEFMT

    logging.basicConfig(
        level=logging.INFO,
        format=log_format,
        datefmt=datefmt,
    )

    # Skip file handler during tests to avoid polluting filesystem
    if "pytest" in sys.modules or "_pytest" in sys.modules:
        return

    log_dir = Path("~/.local/state/genesis-guardian").expanduser()
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_dir / "guardian.log",
            maxBytes=1_000_000,   # 1 MB
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(logging.Formatter(log_format, datefmt=datefmt))
        logging.getLogger().addHandler(file_handler)
    except OSError:
        logging.getLogger(__name__).warning(
            "Cannot create Guardian log file in %s — file logging disabled",
            log_dir,
        )


def _build_dispatcher(config: GuardianConfig) -> AlertDispatcher:
    """Build the alert dispatcher with configured channels."""
    dispatcher = AlertDispatcher(
        fallback_queue_root=config.state_path / "alerts" / "queue",
    )

    token = config.alert.telegram_bot_token
    chat_id = config.alert.telegram_chat_id
    thread_id = config.alert.telegram_thread_id

    # Try shared mount credentials (auto-propagated from container)
    # Treat each source as atomic — all-or-nothing, never mix sources
    if not token or not chat_id:
        from genesis.guardian.credential_bridge import load_telegram_credentials
        creds = load_telegram_credentials(config.state_dir)
        bridge_token = creds.get("TELEGRAM_BOT_TOKEN", "")
        bridge_chat = creds.get("TELEGRAM_CHAT_ID", "")
        if bridge_token and bridge_chat:
            token = bridge_token
            chat_id = bridge_chat
            thread_id = thread_id or creds.get("TELEGRAM_THREAD_ID", "")

    # Legacy fallback: local secrets.env copy (from pre-bridge installs)
    if not token or not chat_id:
        secrets = load_secrets()
        legacy_token = secrets.get("TELEGRAM_BOT_TOKEN", "")
        legacy_chat = secrets.get("TELEGRAM_CHAT_ID", "")
        if legacy_token and legacy_chat:
            token = legacy_token
            chat_id = legacy_chat
            thread_id = thread_id or secrets.get("TELEGRAM_THREAD_ID", "")

    if token and chat_id:
        dispatcher.add_channel(TelegramAlertChannel(
            bot_token=token,
            chat_id=chat_id,
            thread_id=thread_id or None,
            sent_log_path=config.state_path / "alerts" / "sent_log.jsonl",
        ))
    else:
        logger.warning("No Telegram credentials — alerts will only go to journal")

    return dispatcher


def _alert_from_queue_entry(entry: dict) -> Alert:
    """Rebuild an ``Alert`` from a persisted queue entry (schema v1)."""
    meta = entry.get("meta") or {}
    try:
        severity = AlertSeverity(entry.get("severity", "warning"))
    except ValueError:
        severity = AlertSeverity.WARNING
    return Alert(
        severity=severity,
        title=entry.get("title", ""),
        body=entry.get("body", ""),
        approval_url=meta.get("approval_url"),
        likely_cause=meta.get("likely_cause"),
        proposed_action=meta.get("proposed_action"),
    )


async def _drain_host_alert_queue(
    config: GuardianConfig, dispatcher: AlertDispatcher,
) -> None:
    """Replay queued host alerts through the dispatcher, then bound the queue.

    Never raises — a drain failure must not stop the health check. The replay
    send disables the queue fallback so a still-down channel does not
    re-enqueue the entry it is replaying (see ``AlertDispatcher.send``).
    """
    from genesis.guardian.alert import queue as alert_queue

    root = config.state_path / "alerts" / "queue"

    async def _send(entry: dict) -> bool:
        # Host has no dedup layer: dispatcher.send returns True iff a channel
        # delivered → terminal (unlink); False → still down → keep + stop.
        return await dispatcher.send(
            _alert_from_queue_entry(entry), allow_queue_fallback=False,
        )

    try:
        drained = await alert_queue.drain(root, _send)
        if drained:
            logger.info("Replayed %d queued host alert(s)", drained)
        alert_queue.prune(root)
    except Exception:
        logger.warning("host alert-queue drain failed", exc_info=True)


def _build_provisioning_adapter(config: GuardianConfig):
    """Build a Proxmox provisioning adapter from config + tokens, or None.

    Returns None when provisioning is disabled or unconfigured. Tokens are
    resolved all-or-nothing per source (mirrors ``_build_dispatcher``): the
    first source that carries an audit token supplies BOTH its tokens —
    env → shared-mount bridge → legacy secrets.env. The audit token is
    required (reads); the provision token enables mutations (absent ⇒ a
    read-only adapter — grows will 401 as a safe degradation, never a crash).
    """
    pc = config.provisioning
    if not pc.enabled:
        return None
    if not (pc.api_host and pc.node and pc.vmid):
        logger.warning(
            "provisioning enabled but api_host/node/vmid unset — no adapter built",
        )
        return None

    def _from_env() -> tuple[str, str, str]:
        return (
            os.environ.get("PROXMOX_AUDIT_TOKEN", ""),
            os.environ.get("PROXMOX_PROVISION_TOKEN", ""),
            os.environ.get("PROXMOX_BACKUP_TOKEN", ""),
        )

    def _from_bridge() -> tuple[str, str, str]:
        from genesis.guardian.credential_bridge import load_provisioning_credentials
        creds = load_provisioning_credentials(config.state_dir)
        return (
            creds.get("PROXMOX_AUDIT_TOKEN", ""),
            creds.get("PROXMOX_PROVISION_TOKEN", ""),
            creds.get("PROXMOX_BACKUP_TOKEN", ""),
        )

    def _from_legacy() -> tuple[str, str, str]:
        secrets = load_secrets()
        return (
            secrets.get("PROXMOX_AUDIT_TOKEN", ""),
            secrets.get("PROXMOX_PROVISION_TOKEN", ""),
            secrets.get("PROXMOX_BACKUP_TOKEN", ""),
        )

    audit = provision = backup = ""
    for source in (_from_env, _from_bridge, _from_legacy):
        a, p, b = source()
        a, p, b = a.strip(), p.strip(), b.strip()
        if a:  # all-or-nothing: this source owns all its tokens
            audit, provision, backup = a, p, b
            break

    if not audit:
        logger.warning(
            "provisioning enabled but no PROXMOX_AUDIT_TOKEN in env/bridge/secrets",
        )
        return None

    from genesis.guardian.provisioning.proxmox import ProxmoxAdapter
    return ProxmoxAdapter(
        pc, audit_token=audit, provision_token=provision, backup_token=backup,
    )


async def _maybe_propose_provisioning(
    config: GuardianConfig,
    dispatcher: AlertDispatcher,
) -> None:
    """Autonomous pool-crit → PROPOSE a disk grow (Genesis-DOWN path only).

    Caller gates on ``genesis_down`` — invoked only when the main Genesis bot
    is dead, so the guardian's getUpdates approval read is uncontended. When
    Genesis is UP the container owns any grow; the guardian just alerts.
    Never raises into the tick.
    """
    pc = config.provisioning
    if not (pc.enabled and pc.propose_on_pool_crit):
        return
    adapter = _build_provisioning_adapter(config)
    if adapter is None:
        return
    from genesis.guardian.provisioning.flow import maybe_propose_pool_grow
    from genesis.guardian.provisioning.ledger import ProvisioningLedger

    try:
        await maybe_propose_pool_grow(
            config, adapter, dispatcher, ProvisioningLedger(config.state_dir),
        )
    except Exception:
        logger.warning("autonomous pool-grow proposal failed", exc_info=True)


def _heartbeat_payload(standdown: str | None = None) -> dict:
    """Build the Guardian heartbeat payload.

    ``standdown`` names the active stand-down (``"gateway_pause"`` /
    ``"maintenance"``) so health surfaces can tell an intentional, alive-but-not-
    watching Guardian (DEGRADED) from a fully-monitoring one (HEALTHY). The
    process is alive either way — the container watchdog stays quiet — but
    ``probe_guardian`` must not report HEALTHY while a check cycle is skipped.
    Absent/None on the normal end-of-cycle heartbeat.
    """
    uptime_s = (datetime.now(UTC) - _STARTED_AT).total_seconds()
    payload: dict = {
        "guardian_alive": True,
        "timestamp": datetime.now(UTC).isoformat(),
        "uptime_s": round(uptime_s),
    }
    if standdown:
        payload["standdown"] = standdown
    return payload


async def _write_guardian_heartbeat(
    config: GuardianConfig, standdown: str | None = None
) -> None:
    """Write heartbeat file into the container so Genesis knows Guardian is alive.

    ``standdown`` (when set) marks the heartbeat as an intentional stand-down so
    ``probe_guardian`` reports DEGRADED rather than HEALTHY for the skipped cycle.
    Uses stdin pipe instead of heredoc to avoid shell injection.
    """
    heartbeat = json.dumps(_heartbeat_payload(standdown))

    try:
        # Use stdin pipe — avoids heredoc injection risk
        proc = await asyncio.create_subprocess_exec(
            "incus", "exec", config.container_name, "--",
            "su", "-", "ubuntu", "-c",
            "mkdir -p ~/.genesis && cat > ~/.genesis/guardian_heartbeat.json",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr_bytes = await asyncio.wait_for(
            proc.communicate(input=heartbeat.encode("utf-8")),
            timeout=10.0,
        )
        if proc.returncode != 0:
            logger.error(
                "Failed to write guardian heartbeat: %s",
                stderr_bytes.decode("utf-8", errors="replace"),
            )
    except TimeoutError:
        logger.error("Guardian heartbeat write timed out", exc_info=True)
        # wait_for cancelled communicate() but left the child running — kill and
        # reap it, or a wedged incus/container orphans a process every tick (the
        # stand-down paths call this each cycle during a long pause).
        try:
            proc.kill()
            # Bound the reap: a D-state (uninterruptible) incus child could defer
            # SIGKILL, so don't let the wait stall the tick indefinitely.
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except (TimeoutError, ProcessLookupError, OSError):
            pass
    except OSError as exc:
        logger.error("Guardian heartbeat write failed: %s", exc)


def _gateway_pause_active(
    config: GuardianConfig, now: datetime | None = None
) -> bool:
    """True if a live, unexpired gateway pause file is present — stand down.

    The gateway ``pause`` verb writes ``<state_dir>/paused.json`` with an
    ``expires_at`` (its built-in TTL) across a deploy's server restart. We honor
    it only while unexpired AND only if ``expires_at`` is within
    ``gateway_pause_max_ahead_s`` of now — a bad writer or clock skew must never
    mute the watchdog for hours. A missing ``expires_at``, a malformed file, or
    ``paused: false`` all read as NOT active: fail safe toward monitoring, since
    indefinite stand-down is the ``maintenance_file``'s job, not this file's.
    This is distinct from the container ``~/.genesis/paused.json`` (the shared
    runtime kill switch) — this file is host-side and self-expiring.
    """
    now = now or datetime.now(UTC)
    pause_file = config.state_path / "paused.json"
    try:
        if not pause_file.exists():
            return False
        data = json.loads(pause_file.read_text())
        # Valid JSON can still be a non-object (e.g. `123`, `[..]`); `.get` on
        # those raises AttributeError, which must NOT escape into run_check
        # (it would abort the cycle, withhold the heartbeat, and read as DOWN).
        # `paused` must be the literal boolean True — a truthy-but-non-bool value
        # ("false", 1, "yes", {}) is malformed and must NEVER mute the watchdog
        # (e.g. an operator hand-editing "paused":"false" to cancel a pause).
        if not isinstance(data, dict) or data.get("paused") is not True:
            return False
        expires_raw = data.get("expires_at")
        if not expires_raw:
            logger.warning(
                "Gateway pause file has no expires_at — ignoring (use the "
                "maintenance_file for indefinite stand-down): %s",
                pause_file,
            )
            return False
        expires_at = datetime.fromisoformat(expires_raw)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at <= now:
            return False  # expired — the deploy pause self-healed
        if expires_at > now + timedelta(seconds=config.gateway_pause_max_ahead_s):
            logger.warning(
                "Gateway pause expires_at too far ahead (>%ds) — ignoring as "
                "suspect: %s",
                config.gateway_pause_max_ahead_s,
                expires_raw,
            )
            return False
        return True
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("Gateway pause file unreadable/malformed — ignoring: %s", exc)
        return False


async def run_check(config: GuardianConfig | None = None) -> None:
    """Run a single Guardian health check cycle.

    This is the main entry point called by __main__.py via asyncio.run().
    Each invocation is a complete check cycle — no persistent state beyond
    the state file on disk.
    """
    if config is None:
        config = load_config()
    # For _probe_confirmed_healthy: a probe recorded before this instant is an
    # EARLIER tick's, never this tick's verdict.
    tick_started = datetime.now(UTC)

    # A stand-down still writes the heartbeat: the Guardian PROCESS is alive and
    # deliberately not watching, so it must not read as DOWN to the container
    # watchdog (watchdog.py, 300s stale threshold), which would otherwise SSH-
    # restart it and page the mirror of the alert we suppress here.
    maintenance_path = Path(config.maintenance_file)
    if maintenance_path.exists():
        logger.info(
            "Maintenance mode active — standing down (remove %s to resume)",
            maintenance_path,
        )
        await _write_guardian_heartbeat(config, standdown="maintenance")
        return

    # Gateway-driven, self-expiring stand-down (a deploy pauses us across the
    # server restart via the gateway `pause` verb) — beside the maintenance
    # stand-down, but bounded by expires_at so a killed deploy can't mute us.
    if _gateway_pause_active(config):
        logger.info("Gateway pause active — standing down (deploy in progress)")
        await _write_guardian_heartbeat(config, standdown="gateway_pause")
        return

    state_path = config.state_path / "state.json"
    config.state_path.mkdir(parents=True, exist_ok=True)

    # Load persistent state
    sm = ConfirmationStateMachine(config)
    sm.load_state(state_path)

    # Each timer tick is a fresh oneshot process, so the state on disk is the
    # only continuity — including across a host reboot, where an escalation
    # episode would otherwise resume mid-climb against a container that is
    # legitimately still bootstrapping. Recovery budgets are preserved; see
    # ConfirmationStateMachine.reset_if_rebooted.
    #
    # Contained like every other host-side helper in this tick: this runs BEFORE
    # the heartbeat write and the `finally: save_state`, so an exception here
    # would leave the Guardian silent and get it restart-looped by the container
    # watchdog — a worse outcome than carrying stale state for one tick.
    try:
        sm.reset_if_rebooted(read_boot_id())
    except Exception:
        logger.warning(
            "boot-aware state reset failed — carrying state forward", exc_info=True,
        )

    dispatcher = _build_dispatcher(config)
    snapshots = SnapshotManager(config)
    diagnosis_engine = DiagnosisEngine(config)
    recovery_engine = RecoveryEngine(config, sm, snapshots, dispatcher)

    # F.3: drain any alerts queued while host→Telegram was down BEFORE running
    # the cycle — a recovered channel flushes the backlog first, and new
    # failures this tick re-enqueue behind it. Best-effort; never blocks a check.
    await _drain_host_alert_queue(config, dispatcher)

    # BEFORE the cycle, deliberately. _check_cycle can invoke DiagnosisEngine,
    # which runs the host's `claude -p` with cc.timeout_s (default 3600s) — the
    # SAME binary the guard-layer watch's host leg probes. Sequencing the watch
    # after it would queue the detector behind the very operation whose failure it
    # exists to detect: with the container down and that binary wedged, each
    # observation the confirmation ladder needs could take an hour, so the alert
    # arrives late or never in the exact outage it was built for. The watch takes
    # no action and never touches the state machine, so running it first is free.
    await _check_guard_layer_and_alert(config, dispatcher)

    # Pool relief, also BEFORE the cycle and for the same reason: a filling
    # pool is most likely exactly when the cycle is busy (a container outage →
    # diagnosis for up to cc.timeout_s), and relief that waits behind it
    # arrives an hour later in this tick. (The tick is a oneshot, so the NEXT
    # tick still waits for this one's diagnosis: during an outage relief runs
    # about hourly — against a pool whose container is down and so barely
    # writing.) Measures, and frees at most ONE guardian-owned snapshot per
    # tick when free space is at or below its reserve. Never raises.
    # This pass runs BEFORE this tick's health probe, so it never deletes a
    # rollback (healthy) snapshot: a container that failed since the last tick
    # still reads HEALTHY here, and the cycle below may need SNAPSHOT_ROLLBACK
    # (review, round 3). Rollback snapshots are only freed by the post-cycle
    # pass, on a tick the probe confirmed HEALTHY.
    await _check_pool_relief(
        config, dispatcher, snapshots, healthy_confirmed=False, alert_when_deferred=False,
    )

    try:
        await _check_cycle(config, sm, dispatcher, snapshots, diagnosis_engine, recovery_engine)
        # Post-probe relief: rollback snapshots may go only if THIS tick's
        # probe found the container healthy. Not "the state is HEALTHY": the
        # state machine also reaches HEALTHY with the container still down
        # (auto-reset after CONFIRMED_DEAD, unpause, an approval's RECOVERED —
        # review). The shared settle stamp keeps this pass from deleting again
        # right after the pre-cycle pass did.
        probe_healthy = _probe_confirmed_healthy(sm, tick_started)
        await _check_pool_relief(
            config, dispatcher, snapshots, healthy_confirmed=probe_healthy,
        )
        # Heartbeat means "Guardian process is alive and watching" —
        # NOT "Genesis container is healthy". Any successful check cycle
        # (regardless of resulting state) should refresh liveness. A
        # crashed _check_cycle raises out before reaching here, which
        # correctly withholds the heartbeat — that is a real Guardian
        # failure that Genesis-side monitoring should see. Written BEFORE
        # snapshot maintenance (a window pass can wait out several slow
        # deletes) and the pool check (the autonomous provisioning propose
        # below can block on an APPROVE for up to approval_timeout_s):
        # liveness must not hinge on either completing.
        await _write_guardian_heartbeat(config)
        # Snapshot lifecycle maintenance runs regardless of resulting state —
        # a guardian stuck in confirmed_dead/recovering for weeks must still
        # enforce expiry + prune stale snapshots (the incident: prune only ran
        # in HEALTHY, so it never fired while the pool silently filled).
        # is_healthy reflects THIS tick's post-cycle state: the daily healthy
        # snapshot (offline rollback lifeline) is only taken when HEALTHY.
        await _maintain_snapshots(
            config,
            snapshots,
            # The probe's verdict, not the state (see _probe_confirmed_healthy):
            # a "healthy" snapshot of a container that is still down would
            # rotate the real lifeline out (review).
            is_healthy=probe_healthy,
            snapshot_size_history=sm.state.snapshot_size_history,
            dispatcher=dispatcher,
        )
        # Container-swap invariant (silent-skip class): host-setup sets
        # limits.memory.swap at creation, but an install that advances via bare
        # git pull never re-runs host-setup — reconcile the knob (persistent
        # config + live cgroup) on observed state so a memory spike degrades
        # into swap pressure instead of the D-state OOM-thrash wedge. Runs
        # BEFORE the storage-pool block: that path can wait up to
        # approval_timeout_s on a Telegram APPROVE, and a box wedging on
        # missing swap (the pool-crit + genesis_down case) must get the live
        # cgroup fix at the START of the tick, not after a 30-minute wait. Two
        # cheap reads on the healthy path.
        await _check_container_swap_and_alert(config, dispatcher)
        # Storage-pool monitoring runs every cycle regardless of state — a
        # filling thin pool is the exact silent failure that caused the outage.
        # genesis_down gates the autonomous provisioning propose: only when
        # Genesis is CONFIRMED_DEAD is the main bot not polling, so only then
        # can the guardian read an APPROVE via getUpdates without a 409.
        await _check_storage_pool_and_alert(
            config, dispatcher,
            genesis_down=(sm.current_state == GuardianState.CONFIRMED_DEAD),
        )
        # Guardian-side RAM tiered alert (E-rest PR-E1). The container's own RAM
        # alert (infra:container_memory_high) dies exactly when it thrashes; the
        # guardian pages out-of-band over two axes (container cgroup + host-VM),
        # worst-of. Host /proc read + one best-effort incus-exec — the host axis
        # still fires when the container read stalls.
        await _check_memory_and_alert(config, dispatcher)
        # Credential-file integrity backstop. The container self-heals first; the
        # guardian WARNs on first sight and steps in only after the grace window —
        # covering the window a degraded/dead server's awareness loop can't.
        await _check_credential_integrity_and_alert(config, dispatcher)
        # Git-repository health (F.1) — the PRIMARY detector for the outage class
        # that zeroed .git and disabled REVERT_CODE; a live incus-exec probe, since
        # the container's own awareness check may be dead exactly when it matters.
        await _check_container_git_and_alert(config, dispatcher)
        # Offline git-bundle lifeline (F.4) — archive the newest container-
        # published bundle to a host-only dir + WARN if the archived bundle goes
        # stale. Host-side file ops only, independent of the container verdict.
        await _check_repo_bundle_and_alert(config, dispatcher)
        # Daily auth canary for the recovery brain: only on a tick whose probe
        # found Genesis healthy (during an outage the diagnosis itself takes
        # this path). It runs LAST, so its call (up to a few minutes) never
        # delays the heartbeat or a check, and never widens the gap between the
        # probe and the healthy snapshot that probe_healthy authorises.
        if probe_healthy:
            try:
                from genesis.guardian.cc_canary import maybe_run_cc_canary

                await maybe_run_cc_canary(config, diagnosis_engine, dispatcher)
            except Exception:
                logger.warning("recovery-brain auth canary failed to run", exc_info=True)
    finally:
        # Always save state, even on error
        sm.save_state(state_path)


async def _check_cycle(
    config: GuardianConfig,
    sm: ConfirmationStateMachine,
    dispatcher: AlertDispatcher,
    snapshots: SnapshotManager,
    diagnosis_engine: DiagnosisEngine,
    recovery_engine: RecoveryEngine,
) -> None:
    """Execute the main check logic based on current state."""
    # Step 1: Collect health signals
    snapshot = await collect_all_signals(config)

    # Step 2: Feed to state machine
    transition = sm.process(snapshot)

    logger.info(
        "State: %s → %s (%s)",
        transition.old_state, transition.new_state, transition.reason,
    )

    state = sm.current_state

    # Step 3: Act based on state
    if state == GuardianState.HEALTHY:
        # GUARD-R2-01: on GENUINE recovery from a down-episode we alerted about,
        # send ONE "restored" ping and clear the flag. Gate on snapshot.all_alive
        # so auto-reset (routes CONFIRMED_DEAD→HEALTHY while STILL down,
        # all_alive=False) neither pings nor clears — the storm stays suppressed.
        if sm.state.down_alert_sent and snapshot.all_alive:
            # The flag alone is the right predicate — do NOT also require
            # old_state == CONFIRMED_DEAD.
            #
            # The recovery engine (recovery.py) and the approval gates below
            # clear the flag at their own recovery point AND emit their own
            # success alert, so they cannot double-ping here. But the CC-resolved
            # firewall does NOT clear it, and the AWAITING_SELF_HEAL -> HEALTHY
            # transition does not either — the "Genesis self-healed" alert is
            # behind a branch whose only caller dispatches on
            # state == AWAITING_SELF_HEAL, so it is unreachable. Keying on
            # old_state therefore left the latch stuck True after those
            # episodes, permanently muting every LATER down-alert.
            #
            # A post-reboot episode reset makes that guaranteed rather than
            # occasional: the host reboots while the user is paged "Genesis
            # down", the reset forces current_state to HEALTHY, the container
            # comes back healthy, and the CRITICAL is never closed out. This
            # branch is now the single close-out point for every predecessor.
            await dispatcher.send(Alert(
                severity=AlertSeverity.INFO,
                title="Genesis recovered",
                body="Genesis is back online — all health signals passing.",
            ))
            # A prompt a killed run left open (#5348): buttons off, owner told
            # it is no longer active, before the episode's records are cleared.
            if sm.state.open_gates:
                await _retire_open_gates(sm, _find_telegram_channel(dispatcher))
            sm.clear_down_alert_sent()
        await _handle_healthy(config, snapshots)

    elif state == GuardianState.SIGNAL_DROPPED:
        logger.warning(
            "Signal dropped: %s",
            ", ".join(s.name for s in snapshot.failed_signals),
        )

    elif state == GuardianState.CONFIRMING:
        await _handle_confirming(config, sm, snapshot)

    elif state == GuardianState.SURVEYING:
        await _handle_surveying(
            config, sm, dispatcher, diagnosis_engine, recovery_engine, snapshot,
        )

    elif state == GuardianState.CONTACTING_GENESIS:
        # Handled within _handle_surveying — shouldn't persist between invocations
        logger.warning("Stale CONTACTING_GENESIS state — re-entering survey")
        sm.set_surveying()

    elif state == GuardianState.AWAITING_SELF_HEAL:
        await _handle_awaiting_self_heal(
            config, sm, dispatcher, diagnosis_engine, recovery_engine,
            snapshot,
        )

    elif state == GuardianState.CONFIRMED_DEAD:
        if transition.action_needed:
            # RECOVERED's one transition here, after an action that ran with a
            # `live` drop attempt this episode (#2978): its outcome still needs
            # a decision, so it passes the episode's alert latch once.
            after_action = (
                transition.old_state == GuardianState.RECOVERED
                and _drop_attempt(config, sm) is not None
            )
            await _handle_confirmed_dead(
                config, sm, dispatcher, diagnosis_engine, recovery_engine,
                after_action=after_action,
            )

    elif state == GuardianState.PAUSED:
        if transition.action_needed:
            # Pause reminder or infrastructure failure while paused
            await dispatcher.send(Alert(
                severity=AlertSeverity.INFO,
                title="Genesis pause reminder",
                body=transition.reason,
            ))

    elif state in (GuardianState.RECOVERING, GuardianState.RECOVERED):
        # These are transient states managed by the recovery engine
        pass


async def _handle_healthy(
    config: GuardianConfig,
    snapshots: SnapshotManager,
) -> None:
    """Actions when all probes are healthy."""
    # Heartbeat is written by run_check after each successful check cycle,
    # regardless of state outcome, so HEALTHY no longer needs a direct call.
    # Snapshot lifecycle maintenance moved to _maintain_snapshots (called from
    # run_check for ALL states, not only HEALTHY).


async def _maintain_snapshots(
    config: GuardianConfig,
    snapshots: SnapshotManager,
    is_healthy: bool = False,
    snapshot_size_history: list[int] | None = None,
    dispatcher: AlertDispatcher | None = None,
    now: datetime | None = None,
) -> None:
    """Enforce snapshot expiry, prune, and take the daily healthy snapshot.

    Routine DELETIONS wait for the deletion window (deletion_window.py): prune
    and the superseded healthy snapshot run once per window occurrence
    (``_window_deletions``), and a rotation outside it creates without
    deleting. Setting the window to "any" restores immediate routine
    scheduling; corrected failure stops and pressure cooldowns still apply.

    Runs after every check cycle regardless of guardian state, but the actual
    work (an ``incus config set`` + a list/delete pass) is throttled to once
    per 24h via a marker — the first tick has no marker so both fire
    immediately on deploy, then daily. `snapshots.expiry` is a persistent incus
    setting, so re-asserting it daily is ample and avoids a per-tick subprocess.

    The healthy snapshot (``is_healthy`` must reflect THIS tick's state — never
    snapshot a broken container as "healthy") is the offline SNAPSHOT_ROLLBACK
    lifeline: before this wiring, ``mark_healthy`` had no callers, so rollback
    could never find a target. Taken after prune so the pool is at its
    cleanest; rotation inside ``mark_healthy`` keeps exactly one. It has its
    own daily marker (``.last_healthy``): a refused take retries in ~1h and
    alerts (throttled), without re-running the daily expiry + prune.
    """
    prune_marker = config.state_path / ".last_prune"
    # The healthy snapshot has its OWN cadence marker: a refused refresh
    # retries in ~1h, and sharing the prune marker would re-run the daily
    # expiry + prune every hour for as long as the pool refuses (review).
    # Fall back to the prune marker the first time, so a deploy does not force
    # an immediate extra snapshot.
    healthy_marker = config.state_path / ".last_healthy"
    now = now or datetime.now(UTC)
    window = resolve_window(config)
    # Errors from this maintenance call stop later batches. A later tick
    # re-lists after the persisted settle interval, even if the manager is reused.
    from genesis.guardian.pool_relief import settled

    if settled(config, now):
        snapshots.last_delete_error = None
    # A stuck delete is this batch's fact only: a reused manager must not let
    # it waive the next tick's settle.
    snapshots.last_delete_stuck = None
    before_delete = _routine_delete_guard(config, snapshots, window)
    # Decided BEFORE the prune step re-stamps its own marker below.
    healthy_due = _marker_due(
        healthy_marker if healthy_marker.exists() else prune_marker, 24,
    )

    if _marker_due(prune_marker, 24):
        # Idempotent — keep incus daemon-side expiry in force (guardian-
        # independent safety net that fires even if the guardian later dies).
        try:
            await snapshots.enforce_expiry_policy()
        except Exception:
            logger.warning("enforce_expiry_policy failed", exc_info=True)
        if window.any_time:
            try:
                pruned = await snapshots.prune()
                if pruned > 0:
                    logger.info("Pruned %d old snapshots", pruned)
            except Exception:
                logger.warning("Snapshot prune failed", exc_info=True)
        _touch_marker(prune_marker, now)
    if not window.any_time:
        await _window_deletions(
            config, snapshots, window, now, is_healthy=is_healthy,
            before_delete=before_delete,
        )
        await _alert_window_stuck(config, snapshots, dispatcher, window, now)
        await _alert_window_timezone(config, window, dispatcher, now)

    # `is True`: the YAML loader does not coerce, and `healthy_enabled: "false"`
    # is a truthy string (review).
    if not (is_healthy and config.snapshots.healthy_enabled is True):
        return
    if not healthy_due and _marker_due(
        healthy_marker if healthy_marker.exists() else prune_marker, 1,
    ):
        # Due early when NO healthy snapshot exists (pool relief deleted the
        # lifeline, or it never got one) — a rollback target should not wait up
        # to a day for the daily cadence (review). The 1h floor keeps a pool
        # that keeps refusing from being retried every 30s tick.
        try:
            healthy_due = await snapshots.get_latest_healthy() is None
        except Exception:
            logger.warning("could not list healthy snapshots", exc_info=True)
    if not healthy_due:
        return
    # Stamp the cadence BEFORE the work: if the marker cannot persist (a full or
    # read-only state dir), a successful rotation would be "due" again on every
    # 30s tick — continuous snapshot create/delete while host storage is already
    # impaired (review). No durable cadence, no rotation this tick.
    if not _touch_marker(healthy_marker, now):
        logger.warning(
            "cannot persist %s — skipping the healthy snapshot rather than "
            "re-running it every tick", healthy_marker,
        )
        return

    retry_soon = False
    try:
        # Delete-first rotation only while relief is live (the kill switch and
        # alert_only stop every automatic delete) and not settling after its
        # own delete. Whether the snapshots actually hold space is
        # mark_healthy's own, LVM-measured, decision.
        from genesis.guardian.pool_relief import delete_first_allowed

        # The settle runs both ways: relief must not delete again 30s after
        # rotation freed space, before a fresh measurement shows the effect.
        # So the settle stamp is persisted BEFORE mark_healthy may delete, and
        # an unwritable stamp forbids the delete (review: stamping after the
        # delete left relief free to delete again when the write failed).
        # Outside the window ordinary rotation only creates. "any" passes
        # no routine-window callback; pressure still reserves its cooldown.
        defer = {} if window.any_time else {
            "defer_deletes": not window.contains(datetime.now(UTC)),
            "before_delete": before_delete,
        }
        name = await snapshots.mark_healthy(
            snapshot_size_history,
            delete_first_allowed=delete_first_allowed(config),
            reserve_settle=lambda: before_delete(pressure=True),
            # _maintain_snapshots only gets here when THIS tick's probe said
            # HEALTHY (is_healthy is the post-cycle state).
            healthy_confirmed=is_healthy,
            **defer,
        )
        if name and defer.get("defer_deletes"):
            await _alert_superseded_surplus(config, snapshots, dispatcher, now)
        elif name and defer:
            await _reopen_window_pass(config, snapshots)
        note = getattr(snapshots, "last_rotation_note", None)
        if name:
            logger.info("Healthy snapshot refreshed: %s", name)
        else:
            retry_soon = True
            refusal = getattr(snapshots, "last_refusal", None)
            logger.warning(
                "Healthy snapshot NOT taken (%s) — offline rollback lifeline "
                "not refreshed this cycle; retrying in ~1h",
                refusal if isinstance(refusal, str) else "unknown",
            )
        # A refused rotation used to be only the log line above, and a week of
        # them preceded a thin pool filling to 100%. Say it out loud — but
        # throttled (the retry is hourly), and only when the throttle stamp
        # persisted, so an unwritable state dir cannot page every hour.
        refused_marker = config.state_path / ".healthy_refused_alert"
        if name:
            refused_marker.unlink(missing_ok=True)
        # A delete-first that actually deleted the lifeline alerts at once;
        # everything else a refused refresh says (including an unconfirmed,
        # timed-out delete) waits for the throttle (review: those bypassed it
        # and paged hourly).
        send = isinstance(note, str) and getattr(snapshots, "last_rotation_deleted", False) is True
        if not name and _marker_due(refused_marker, config.storage_pool.realert_hours):
            send = _touch_marker(refused_marker, now) or send
        if send:
            await _alert_healthy_snapshot(
                dispatcher, name, note if isinstance(note, str) else None,
                getattr(snapshots, "last_refusal", None),
            )
    except Exception:
        retry_soon = True
        logger.warning("Healthy snapshot take failed", exc_info=True)

    if retry_soon:
        _touch_marker(healthy_marker, now - timedelta(hours=23))


# Superseded healthy snapshots at which a deferred rotation alerts: one is the
# normal state between a rotation and the next window; two means a window
# passed without removing it (the guardian was down, or its delete failed).
_SUPERSEDED_ALERT_AT = 2


def _routine_delete_guard(config, snapshots, window):
    """Per-maintenance authorization, checked at each routine delete boundary.

    Pressure bypasses the window, never the settle or a failed reservation.
    Every delete waits the settle interval since the last action, so routine
    deletes are never stacked: a window pass deletes one snapshot and the next
    pass continues. The one exception is the delete right after a DEFINITE
    failure in this batch (``last_delete_stuck``): that attempt deleted
    nothing, so there is no stall to wait out, and a snapshot that will not
    delete must not hold every routine delete behind it.
    Only a real candidate reserves the shared cooldown. A stamp followed by
    a closed window leaves a conservative cooldown, just as a killed process
    after the stamp would. No-op passes never touch it.
    """
    from genesis.guardian.pool_relief import record_action, settled

    started = False
    stopped = False

    def allowed(*, pressure: bool = False) -> bool:
        nonlocal started, stopped
        stuck = started and isinstance(getattr(snapshots, "last_delete_stuck", None), str)
        failed = isinstance(getattr(snapshots, "last_delete_error", None), str)
        stopped = stopped or (failed and not stuck)
        now = datetime.now(UTC)
        # Each boundary re-resolves the window too (still_open): the host
        # clock's zone can move mid-pass, and the pass's copy would judge the
        # old one.
        if stopped or (not pressure and not still_open(config, window, now)):
            return False
        if (pressure or not stuck) and not settled(config, now):
            return False
        if not record_action(config, now):
            stopped = True
            return False
        started = True
        # The stamp itself can block on storage. Do not reuse its start time.
        return pressure or still_open(config, window, datetime.now(UTC))

    return allowed


async def _window_deletions(
    config, snapshots, window, now: datetime, *, is_healthy: bool = False,
    before_delete=None,
) -> None:
    """The deletion window's pass: prune, then the superseded healthy
    snapshots. Prune also takes what incus itself would expire before the next
    window opens (its daemon deletes expired snapshots on its own schedule).

    Done once per window occurrence — but "done" is stamped only when it is
    VERIFIED: prune saw a full listing and every delete succeeded, and a fresh
    listing shows no superseded healthy snapshot left. A failed list or delete
    is retried on the next tick inside the window rather than read as "nothing
    to delete"; a window the guardian missed is caught up by the next one.
    An in-window healthy refresh that leaves a superseded snapshot clears the
    stamp (``_reopen_window_pass``), so a later pass rotates it.
    Superseded healthy snapshots are rotated only on a probe-confirmed healthy
    tick: deleting one mid-incident would start a long filesystem stall while
    recovery runs (recovery only ever restores the newest).
    """
    start = window.occurrence_start(now)
    if start is None:
        return
    marker = config.state_path / ".last_window_deletes"
    try:
        last = datetime.fromisoformat(marker.read_text().strip())
        if start <= last <= now:
            return  # already done in this occurrence
    except (OSError, ValueError, TypeError):
        pass  # absent or unreadable: due
    # A read-only failed attempt needs retry pacing, but is not evidence of
    # a deletion and must not delay reserve relief. Keep that timestamp in
    # the existing per-maintenance marker convention instead of last_action.
    from genesis.guardian.pool_relief import settled

    attempt = config.state_path / ".last_window_attempt"
    if not settled(config, now) or not _marker_due(attempt, 5 / 60, now=now):
        return
    if not _touch_marker(attempt, now):
        return
    if before_delete is None:
        before_delete = _routine_delete_guard(config, snapshots, window)
    if window.tz_source == "fallback":
        logger.warning(
            "Deletion window runs in UTC: this host names no user timezone — set "
            "snapshots.deletion_window_timezone in guardian.yaml",
        )
    done = False
    try:
        pruned = await snapshots.prune(
            expires_before=window.next_open(now), before_delete=before_delete,
        )
        pruned_all = getattr(snapshots, "last_prune_complete", False) is True
        # Stop at a prune that could not read its listing, or at an UNCERTAIN
        # prune failure (a timeout or failed re-list: the daemon may still be
        # deleting); the retry comes after the settle. A snapshot that
        # definitely failed must not hold the rotation back.
        uncertain = getattr(snapshots, "last_prune_read", False) is not True or (
            isinstance(getattr(snapshots, "last_delete_error", None), str)
            and not isinstance(getattr(snapshots, "last_delete_stuck", None), str)
        )
        rotated = (
            await snapshots.rotate_superseded(before_delete=before_delete)
            if is_healthy and not uncertain else 0
        )
        stuck = getattr(snapshots, "stuck_deletes", None)
        if isinstance(stuck, list) and stuck:
            # Named by the first tick after the window, if still there then.
            _record_stuck(config, stuck)
        left = await snapshots.superseded_healthy()
        done = (
            pruned_all and left == []
            and not isinstance(getattr(snapshots, "last_delete_error", None), str)
        )
        logger.info(
            "Deletion window (%s): pruned %d, rotated %d superseded healthy%s",
            window.describe(), pruned, rotated,
            "" if done else " — incomplete, retrying after the settle interval",
        )
    except Exception:
        logger.warning("deletion-window pass failed", exc_info=True)
    if done:
        _touch_marker(marker, now)


async def _reopen_window_pass(config, snapshots) -> None:
    """A refresh inside the open window can leave the snapshot it superseded
    (its rotation waits the settle after the window pass's own delete). That
    pass may already be stamped done, which would leave the superseded one for
    the next day: clear the stamp so a later pass, after the settle, rotates
    it. A failed listing clears it too; the pass re-reads and decides."""
    try:
        left = await snapshots.superseded_healthy()
    except Exception:
        logger.warning(
            "could not list superseded healthy snapshots; re-opening the window pass",
            exc_info=True,
        )
        left = None
    if left == []:
        return
    try:
        (config.state_path / ".last_window_deletes").unlink(missing_ok=True)
    except OSError:
        logger.warning("could not re-open the deletion window's pass", exc_info=True)


# Snapshots whose delete definitely failed in the open window, one per line.
# Written by the window's passes, read and removed by the first tick after it.
_WINDOW_STUCK = ".window_stuck"


def _record_stuck(config, names: list[str]) -> None:
    from genesis.util.atomic import atomic_write_text

    path = config.state_path / _WINDOW_STUCK
    try:
        known = set(path.read_text().split())
    except OSError:
        known = set()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, "\n".join(sorted(known | set(names))) + "\n")
    except OSError:
        logger.warning("could not write %s", path, exc_info=True)


async def _alert_window_stuck(config, snapshots, dispatcher, window, now: datetime) -> None:
    """After the window: WARN (throttled) naming each snapshot whose delete
    definitely failed in it and that a fresh listing still shows. Never
    raises: an unwritable state dir must not skip the rest of the tick."""
    path = config.state_path / _WINDOW_STUCK
    try:
        if window.contains(now) or not path.exists():
            return
        names = set(path.read_text().split())
        meta = await snapshots.list_snapshot_meta_strict()
        if meta is None:
            return  # retried next tick
        still = sorted(names & {n for n, _ in meta})
        path.unlink(missing_ok=True)
    except Exception:
        logger.warning("could not check the window's undeleted snapshots", exc_info=True)
        return
    if not still:
        return
    logger.warning("Deletion window ended with undeleted snapshots: %s", ", ".join(still))
    marker = config.state_path / ".window_stuck_alert"
    if dispatcher is None or not _marker_due(marker, config.storage_pool.realert_hours):
        return
    if not _touch_marker(marker, now):
        return
    try:
        await dispatcher.send(Alert(
            severity=AlertSeverity.WARNING,
            title="Snapshot would not delete in the deletion window",
            body=(
                f"The deletion window ({window.describe()}) ended with "
                f"{', '.join(still)} still present: each delete failed with a definite "
                "error, so the window skipped it and deleted the rest. It was retried "
                "after each settle interval while the window was open, and is retried in "
                "the next window; pool relief still frees space under pressure."
            ),
        ))
    except Exception:
        logger.warning("failed to send stuck-snapshot alert", exc_info=True)


async def _alert_window_timezone(config, window, dispatcher, now: datetime) -> None:
    """WARN (throttled) when a configured window timezone could not be used."""
    configured = getattr(config.snapshots, "deletion_window_timezone", "")
    if window.any_time or not (isinstance(configured, str) and configured.strip()):
        return
    if window.tz_source == "config" or dispatcher is None:
        return
    marker = config.state_path / ".window_tz_alert"
    if not _marker_due(marker, config.storage_pool.realert_hours) or not _touch_marker(marker, now):
        return
    try:
        await dispatcher.send(Alert(
            severity=AlertSeverity.WARNING,
            title="Deletion window timezone is invalid",
            body=(
                f"snapshots.deletion_window_timezone={configured.strip()!r} is not a zone "
                f"this host knows, so the window runs as {window.describe()}. Set an IANA "
                "name (for example Europe/Berlin) in guardian.yaml."
            ),
        ))
    except Exception:
        logger.warning("failed to send window-timezone alert", exc_info=True)


async def _alert_superseded_surplus(config, snapshots, dispatcher, now: datetime) -> None:
    """WARN (throttled) when superseded healthy snapshots outlive a window."""
    try:
        superseded = await snapshots.superseded_healthy()
    except Exception:
        logger.warning("could not count superseded healthy snapshots", exc_info=True)
        return
    if superseded is None or len(superseded) < _SUPERSEDED_ALERT_AT or dispatcher is None:
        return
    marker = config.state_path / ".superseded_alert"
    if not _marker_due(marker, config.storage_pool.realert_hours) or not _touch_marker(marker, now):
        return
    window = resolve_window(config)
    try:
        await dispatcher.send(Alert(
            severity=AlertSeverity.WARNING,
            title="Superseded healthy snapshots are piling up",
            body=(
                f"{len(superseded)} superseded healthy snapshots wait for the deletion "
                f"window ({window.describe()}): {', '.join(superseded)}. Each is "
                "normally deleted in the next window; pool relief still frees them "
                "under pressure."
            ),
        ))
    except Exception:
        logger.warning("failed to send superseded-snapshot alert", exc_info=True)


def _probe_confirmed_healthy(sm, since: datetime) -> bool:
    """True only when THIS tick's health probe found the container healthy.

    The state machine's HEALTHY is not that: it is also reached with every
    signal down (auto-reset out of CONFIRMED_DEAD, unpause, an approval's
    RECOVERED). ``process()`` records every probe in ``signal_history`` with
    its time and ``all_alive``, so the verdict is the LAST entry — provided it
    was recorded during this tick (a tick that never probed must not reuse an
    older one) and the state is HEALTHY too. Anything unreadable → False.
    """
    try:
        if sm.current_state != GuardianState.HEALTHY:
            return False
        hist = sm.state.signal_history
        if not hist or not isinstance(hist[-1], dict) or hist[-1].get("all_alive") is not True:
            return False
        at = datetime.fromisoformat(str(hist[-1].get("at")))
        return at >= since
    except (AttributeError, TypeError, ValueError):
        return False


def _marker_due(marker: Path, hours: float, *, now: datetime | None = None) -> bool:
    """True when ``marker`` (an ISO timestamp file) is absent, unreadable, in
    the future, or older than ``hours``."""
    try:
        last = datetime.fromisoformat(marker.read_text().strip())
        now = now or datetime.now(UTC)
        return last > now or (now - last) >= timedelta(hours=hours)
    except (OSError, ValueError, TypeError):
        # TypeError: a timezone-less stamp (a hand edit) or a non-numeric
        # `hours` — due, never an exception that skips the heartbeat.
        return True


def _touch_marker(marker: Path, when: datetime | None = None) -> bool:
    """Write an ISO timestamp marker; False when it could not be written."""
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text((when or datetime.now(UTC)).isoformat())
    except OSError:
        logger.warning("could not write %s", marker, exc_info=True)
        return False
    return True


async def _alert_healthy_snapshot(
    dispatcher: AlertDispatcher | None,
    name: str | None,
    note: str | None,
    refusal: object,
) -> None:
    """WARN when the rollback lifeline could not be refreshed normally."""
    if dispatcher is None:
        return
    if name:
        title = "Healthy snapshot rotated delete-first"
        body = f"{note}. The pool refused a create-first rotation."
    else:
        title = "Healthy snapshot NOT refreshed"
        why = refusal if isinstance(refusal, str) else "unknown"
        body = (
            f"The daily rollback snapshot was not taken ({why}); retrying in ~1h. "
            + (f"{note}. " if note else "")
            + "If the pool refused it, pool relief frees guardian snapshots once free "
            "space reaches its reserve (storage_pool.min_reserve_pct)."
        )
    try:
        await dispatcher.send(Alert(severity=AlertSeverity.WARNING, title=title, body=body))
    except Exception:
        logger.warning("failed to send healthy-snapshot alert", exc_info=True)


_POOL_TIER_SEVERITY = {
    "warn": AlertSeverity.WARNING,
    "high": AlertSeverity.WARNING,
    "crit": AlertSeverity.CRITICAL,
}


async def _check_credential_integrity_and_alert(
    config: GuardianConfig, dispatcher: AlertDispatcher,
) -> None:
    """Guardian-side credential-integrity backstop (delegates to cred_watch).

    Never raises into the tick — a check exec failure is 'no signal', not an
    alert (container-down is the state machine's job)."""
    try:
        from genesis.guardian.cred_watch import check_credential_integrity_and_alert
        await check_credential_integrity_and_alert(config, dispatcher)
    except Exception:
        logger.warning("credential-integrity watch failed", exc_info=True)


async def _check_container_swap_and_alert(
    config: GuardianConfig, dispatcher: AlertDispatcher,
) -> None:
    """Guardian-side container-swap invariant reconciler (delegates to swap_watch).

    host-setup sets limits.memory.swap at creation, but an install that
    advances via bare git pull never re-runs host-setup — the guardian
    re-asserts the knob (persistent config + live cgroup) on observed state.
    Never raises into the tick."""
    try:
        from genesis.guardian.swap_watch import check_container_swap_and_alert
        await check_container_swap_and_alert(config, dispatcher)
    except Exception:
        logger.warning("container-swap watch failed", exc_info=True)


async def _check_container_git_and_alert(
    config: GuardianConfig, dispatcher: AlertDispatcher,
) -> None:
    """Guardian-side git-health watch (delegates to git_watch).

    Live incus-exec probe of the container's local git — the PRIMARY detector,
    since the rootfs-RO outage this guards against can take the container's own
    awareness-loop alerting down. Never raises into the tick."""
    try:
        from genesis.guardian.git_watch import check_container_git_and_alert
        await check_container_git_and_alert(config, dispatcher)
    except Exception:
        logger.warning("git-health watch failed", exc_info=True)


async def _check_guard_layer_and_alert(
    config: GuardianConfig, dispatcher: AlertDispatcher,
) -> None:
    """Can the agent tooling still EVALUATE? ALERT-ONLY - this watch takes no action.

    Lazy import (cycle avoidance) inside its own try/except, so a crash here can
    never abort the tick or the watches after it.
    """
    try:
        from genesis.guardian.guard_layer_watch import check_guard_layer_and_alert
        await check_guard_layer_and_alert(config, dispatcher)
    except Exception:
        logger.warning("guard-layer watch failed", exc_info=True)


async def _check_repo_bundle_and_alert(
    config: GuardianConfig, dispatcher: AlertDispatcher,
) -> None:
    """Guardian-side offline-bundle archive + freshness watch (delegates to
    bundle_watch). Pure host-side file ops — archives the newest container-
    published bundle to a host-only dir and WARNs when it goes stale. Never
    raises into the tick."""
    try:
        from genesis.guardian.bundle_watch import check_repo_bundle_and_alert
        await check_repo_bundle_and_alert(config, dispatcher)
    except Exception:
        logger.warning("repo-bundle watch failed", exc_info=True)


async def _check_memory_and_alert(
    config: GuardianConfig,
    dispatcher: AlertDispatcher,
) -> None:
    """Guardian-side RAM tiered alert (delegates to memory_watch). Out-of-band
    backstop for the container's own RAM alert, which dies under the exact
    pressure it detects. Never raises into the tick."""
    try:
        from genesis.guardian.memory_watch import check_memory_and_alert
        await check_memory_and_alert(config, dispatcher)
    except Exception:
        logger.warning("RAM watch failed", exc_info=True)


async def _check_pool_relief(
    config: GuardianConfig,
    dispatcher: AlertDispatcher,
    snapshots: SnapshotManager,
    *,
    healthy_confirmed: bool = False,
    alert_when_deferred: bool = True,
) -> None:
    """Pool relief pass (delegates to pool_relief). Never raises.

    A relief pass that crashes every tick would otherwise be a journal line
    nobody reads — the exact silence this feature exists to end — so a crash
    also alerts, at most daily, and only when that throttle stamp persisted.
    """
    try:
        from genesis.guardian.pool_relief import check_pool_relief

        outcome = await check_pool_relief(
            config, dispatcher, snapshots,
            healthy_confirmed=healthy_confirmed, alert_when_deferred=alert_when_deferred,
        )
        acted = outcome.split(":", 1)[0] in (
            "deleted", "delete_failed", "list_failed", "no_target", "state_unwritable",
            "unmeasured", "ambiguous_pool", "no_signal", "delete_indeterminate",
            "lifeline_protected", "pool_changed", "extended", "extend_indeterminate",
            "early_no_target", "extend_stopped",
        )
        (logger.warning if acted else logger.info)("pool relief: %s", outcome)
    except Exception as exc:
        logger.warning("pool relief failed", exc_info=True)
        marker = config.state_path / ".pool_relief_error"
        if _marker_due(marker, 24) and _touch_marker(marker):
            try:
                await dispatcher.send(Alert(
                    severity=AlertSeverity.WARNING,
                    title="Pool relief is failing",
                    body=(
                        f"The pool relief pass raised {type(exc).__name__}: "
                        f"{str(exc)[:300]}. The guardian will NOT free "  # the channel escapes
                        "pool space until this is fixed; the tier alerts still run. "
                        "Details in the guardian journal."
                    ),
                ))
            except Exception:
                logger.warning("failed to send relief-failure alert", exc_info=True)


async def _check_storage_pool_and_alert(
    config: GuardianConfig,
    dispatcher: AlertDispatcher,
    genesis_down: bool = False,
) -> None:
    """Measure the host storage pool and emit tiered alerts with hysteresis.

    State (last-alerted tier + timestamp) persists in the guardian state dir so
    the hysteresis survives across the guardian's stateless per-tick invocations.
    Alerts go through the guardian's own dispatcher (host Telegram channel),
    which survives a read-only/dead container — exactly when this matters most.
    """
    cfg = config.storage_pool
    if not cfg.enabled:
        capacity_pressure.publish(config.shared_path, "disk", "unknown", {})
        return

    try:
        status = await measure_storage_pool(config)
    except Exception:
        logger.warning("storage-pool measurement failed", exc_info=True)
        capacity_pressure.publish(config.shared_path, "disk", "unknown", {})
        return
    # A report with no readable percentage carries no reading: tiering it would
    # read every axis as ``ok``, clear the held tier, and re-page the next tick.
    if not status.detected or (
        status.data_pct is None and status.metadata_pct is None and status.pool_used_pct is None
    ):
        logger.debug("storage-pool has no readable percentage: %s", status.detail)
        capacity_pressure.publish(config.shared_path, "disk", "unknown", {})
        return

    state_file = config.state_path / "pool_alert_state.json"
    last_tier = TIER_OK
    last_alert_at: datetime | None = None
    # ``stored_axes``: the per-axis tiers this file actually holds. The margin
    # reads ``prior_axes``, which falls back to the recorded tier when none are
    # stored; the rise check and the write use only what was stored.
    stored_axes: dict[str, str] = {}
    if state_file.exists():
        try:
            data = json.loads(state_file.read_text())
            last_tier = data.get("tier", TIER_OK)
            raw_at = data.get("last_alert_at")
            last_alert_at = datetime.fromisoformat(raw_at) if raw_at else None
            raw_axes = data.get("axes")
            if isinstance(raw_axes, dict):
                stored_axes = {
                    k: v for k, v in raw_axes.items() if isinstance(v, str) and v in _POOL_TIER_RANK
                }
        except (ValueError, OSError, AttributeError, TypeError):
            pass
    if not isinstance(last_tier, str) or last_tier not in _POOL_TIER_RANK:
        last_tier = TIER_OK
    # A state file from before per-axis tiers: every axis starts at the
    # recorded tier, so an upgrade neither pages nor clears by itself.
    prior_axes = stored_axes or {"data": last_tier, "metadata": last_tier, "pool_used": last_tier}

    # ``tier`` is held by the exit margin (a reading at a line pages once);
    # ``measured`` is the reading alone, and sets severity, the exhaustion
    # warning and the provisioning rung: a pool held at a tier by the margin
    # is not that full.
    axes = pool_axis_tiers(status, cfg, prior_axes)
    tier = worst_of(axes)
    measured = worst_tier(status, cfg)

    now = datetime.now(UTC)
    capacity_pressure.publish(config.shared_path, "disk", measured, {
        "data": status.data_pct, "metadata": status.metadata_pct, "pool": status.pool_used_pct,
    }, now=now)
    decision = decide_alert(tier, last_tier, last_alert_at, now, cfg.realert_hours)
    # The margin holds a tier only so a reading at the line pages once. When the
    # reading is back under every line, the held tier's periodic reminder is not
    # news: it waits, with its clock unchanged, until the reading is over a line
    # again. A rise or a recovery still pages.
    if (
        decision.should_alert
        and not decision.is_resolution
        and tier == last_tier
        and measured == TIER_OK
    ):
        decision = AlertDecision(False, tier, f"held at {tier}; measured ok")
    if not decision.should_alert:
        # One axis held at a tier must not hide another axis rising to it: a
        # rise on any axis is news even when the worst held tier is unchanged.
        # Only an axis that had a tier counts: when ``lvs`` fails, an LVM pool
        # reads as ``pool_used`` alone for a tick, and the data and metadata
        # axes coming back are not a rise.
        for axis, new in axes.items():
            old_tier = stored_axes.get(axis)
            if old_tier is None:
                continue
            if _POOL_TIER_RANK[new] > _POOL_TIER_RANK.get(old_tier, 0):
                decision = AlertDecision(True, tier, f"{axis} rose {old_tier}→{new}")
                break

    if decision.should_alert:
        if decision.is_resolution:
            severity = AlertSeverity.INFO
            title = "Storage pool recovered"
        else:
            severity = _POOL_TIER_SEVERITY.get(measured, AlertSeverity.WARNING)
            title = f"Storage pool {tier.upper()}"
        parts = []
        if status.data_pct is not None:
            parts.append(f"data {status.data_pct:.0f}%")
        if status.metadata_pct is not None:
            parts.append(f"metadata {status.metadata_pct:.0f}%")
        if status.vg_free_bytes is not None:
            parts.append(f"VG free {status.vg_free_bytes / 1024**3:.1f}G")
        if status.pool_used_pct is not None:
            parts.append(f"pool used {status.pool_used_pct:.0f}%")
        body = f"{decision.reason}. " + ", ".join(parts)
        if measured != tier and not decision.is_resolution:
            margin = exit_margin_points(cfg.exit_margin_pct, "storage_pool.exit_margin_pct")
            body += (
                f" (measured {measured}; held at {tier} until the reading falls "
                f"{margin:g} points below the {tier} line)"
            )
        if measured == TIER_CRIT:
            pool_kind = "Thin pool" if status.data_pct is not None else "Storage pool"
            body += (
                f"\n{pool_kind} near exhaustion — add space or free allocation "
                "before it forces the container read-only."
            )
        try:
            await dispatcher.send(Alert(severity=severity, title=title, body=body))
        except Exception:
            logger.warning("failed to send storage-pool alert", exc_info=True)

    # Persist tier every cycle (even without an alert) so a later rise from a
    # silently-decreased tier re-alerts correctly. Only advance the alert
    # timestamp when we actually alerted.
    new_alert_at = now if decision.should_alert else last_alert_at
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps({
            "tier": tier,
            # The axes not read this tick keep their tier, so a tick on the
            # other axis set (a failed ``lvs``) does not erase the margin.
            "axes": {**stored_axes, **axes},
            "last_alert_at": new_alert_at.isoformat() if new_alert_at else None,
        }))
    except OSError:
        logger.warning("failed to persist pool alert state", exc_info=True)

    # Autonomous provisioning rung: only when the pool is CRITICAL *and* Genesis
    # is confirmed down this tick (so the guardian's getUpdates approval read is
    # uncontended — the outage-recovery path). When Genesis is up, the container
    # owns any grow; here we only alerted. The min_repropose_hours damper inside
    # maybe_propose_pool_grow prevents re-offering every tick.
    if measured == TIER_CRIT and genesis_down:
        await _maybe_propose_provisioning(config, dispatcher)


async def _handle_confirming(
    config: GuardianConfig,
    sm: ConfirmationStateMachine,
    initial_snapshot: object,
) -> None:
    """Recheck loop during confirmation phase."""
    # Wait before rechecking (absorbs restart transients)
    await asyncio.sleep(config.confirmation.recheck_delay_s)

    # Recheck
    snapshot = await collect_all_signals(config)
    transition = sm.process(snapshot)

    logger.info(
        "Recheck: %s → %s (%s)",
        transition.old_state, transition.new_state, transition.reason,
    )


async def _handle_surveying(
    config: GuardianConfig,
    sm: ConfirmationStateMachine,
    dispatcher: AlertDispatcher,
    diagnosis_engine: DiagnosisEngine,
    recovery_engine: RecoveryEngine,
    snapshot: object,
) -> None:
    """First contact Genesis, then fall back to diagnosis if Genesis is dark.

    Flow:
      1. Try to contact Genesis via dialogue protocol
      2. If Genesis responds "handling" → AWAITING_SELF_HEAL (wait for it)
      3. If Genesis responds "stand_down" → PAUSED
      4. If Genesis responds "need_help" or is unreachable → full diagnosis
    """
    from genesis.guardian.health_signals import HealthSnapshot

    # Calculate outage duration
    first_failure = sm.state.first_failure_at or datetime.now(UTC).isoformat()
    try:
        duration = (datetime.now(UTC) - datetime.fromisoformat(first_failure)).total_seconds()
    except (ValueError, TypeError):
        duration = 0.0

    # Step 1: Contact Genesis
    sm.set_contacting_genesis()
    logger.info("Contacting Genesis before attempting recovery...")

    request = build_request(
        snapshot=snapshot if isinstance(snapshot, HealthSnapshot) else HealthSnapshot(),
        duration_s=duration,
        guardian_state="surveying",
    )
    response = await send_dialogue(config, request)

    if response.acknowledged:
        logger.info(
            "Genesis responded: status=%s action=%s eta=%ds context=%s",
            response.status, response.action, response.eta_s, response.context,
        )

        if response.status == DialogueStatus.HANDLING:
            # Genesis is aware and acting — give it time
            sm.set_awaiting_self_heal(
                action=response.action,
                eta_s=response.eta_s or 90,  # default 90s if not specified
            )
            logger.info(
                "Genesis is handling it: %s (ETA: %ds)",
                response.action, response.eta_s,
            )
            return

        if response.status == DialogueStatus.STAND_DOWN:
            # Genesis says this is expected — pause
            sm.set_paused(reason=response.context)
            logger.info("Genesis requested stand-down: %s", response.context)
            return

        # NEED_HELP — Genesis explicitly asked for help, proceed to diagnosis
        logger.info("Genesis requested help: %s", response.context)

    else:
        logger.warning(
            "Genesis unreachable or errored: %s", response.context,
        )

    # Step 2: Genesis can't help — full diagnosis and recovery pipeline
    await _proceed_to_diagnosis(
        config, sm, dispatcher, diagnosis_engine, recovery_engine,
    )


async def _handle_awaiting_self_heal(
    config: GuardianConfig,
    sm: ConfirmationStateMachine,
    dispatcher: AlertDispatcher,
    diagnosis_engine: DiagnosisEngine,
    recovery_engine: RecoveryEngine,
    snapshot: object,
) -> None:
    """Event-driven self-heal check. Re-queries Sentinel state each tick.

    Guardian waits as long as Sentinel is in an active state (investigating,
    remediating, awaiting approval). No wall-clock timeout. User sovereignty
    is absolute — if Sentinel is parked on approval for 8 hours, Guardian
    waits 8 hours.

    Proceeds to diagnosis ONLY when:
    - Sentinel escalated (explicitly gave up)
    - Sentinel healthy but probes still fail (fixed wrong thing)
    - Genesis unreachable (Sentinel is down too)
    """
    from genesis.guardian.health_signals import HealthSnapshot

    current = sm.current_state

    if current == GuardianState.HEALTHY:
        logger.info("Genesis self-healed successfully")
        await dispatcher.send(Alert(
            severity=AlertSeverity.INFO,
            title="Genesis self-healed",
            body=f"Genesis fixed itself: {sm.state.dialogue_action}",
        ))
        return

    # Re-query Genesis for updated Sentinel state on each tick.
    # The dialogue endpoint is safe to re-POST: the is_active check
    # prevents re-dispatching Sentinel when it's already running.
    first_failure = sm.state.first_failure_at or datetime.now(UTC).isoformat()
    try:
        duration = (datetime.now(UTC) - datetime.fromisoformat(first_failure)).total_seconds()
    except (ValueError, TypeError):
        duration = 0.0

    request = build_request(
        snapshot=snapshot if isinstance(snapshot, HealthSnapshot) else HealthSnapshot(),
        duration_s=duration,
        guardian_state="awaiting_self_heal",
    )
    response = await send_dialogue(config, request)

    if response.acknowledged and response.sentinel_state:
        sm.update_sentinel_state(response.sentinel_state)
    elif not response.acknowledged:
        # Genesis unreachable — Sentinel is down too
        sm.update_sentinel_state("")

    if current == GuardianState.CONFIRMED_DEAD:
        # State machine already decided to proceed (Sentinel escalated,
        # healthy-but-failing, or unreachable)
        logger.warning(
            "Sentinel state '%s' — proceeding to diagnosis (was: %s)",
            sm.state.sentinel_state or "unreachable",
            sm.state.dialogue_action,
        )
        await _proceed_to_diagnosis(
            config, sm, dispatcher, diagnosis_engine, recovery_engine,
        )
        return

    # Still waiting — Sentinel is active
    logger.info(
        "Waiting for Sentinel (%s): %s",
        sm.state.sentinel_state,
        sm.state.dialogue_action,
    )


def _drop_attempt(config: GuardianConfig, sm: ConfirmationStateMachine) -> dict | None:
    """The state's record of the last drop on `live`, read only with
    recovery.live_engine on (#2978)."""
    return sm.state.live_drop_attempt if config.recovery.live_engine else None


async def _proceed_to_diagnosis(
    config: GuardianConfig,
    sm: ConfirmationStateMachine,
    dispatcher: AlertDispatcher,
    diagnosis_engine: DiagnosisEngine,
    recovery_engine: RecoveryEngine,
) -> None:
    """Full diagnosis and recovery pipeline — Genesis is truly down."""
    await dispatcher.send(Alert(
        severity=AlertSeverity.CRITICAL,
        title="Genesis down — running diagnostics",
        body="Genesis could not be contacted or could not self-heal. "
             "Running full diagnostics...",
    ))
    # GUARD-R2-01: this episode's "down" alert has now fired — subsequent
    # CONFIRMED_DEAD ticks must NOT re-diagnose/re-alert (no 30s storm).
    sm.mark_down_alert_sent()

    diagnostic = await collect_diagnostics(config, _drop_attempt(config, sm))
    signal_summary = json.dumps(sm.state.signal_history[-5:], indent=2)
    diagnosis = await diagnosis_engine.diagnose(diagnostic, signal_summary)

    logger.info(
        "Diagnosis: %s (confidence=%d%%, action=%s, outcome=%s, source=%s)",
        diagnosis.likely_cause,
        diagnosis.confidence_pct,
        diagnosis.recommended_action,
        diagnosis.outcome,
        diagnosis.source,
    )

    # Persist diagnosis to shared mount for Genesis to ingest on recovery
    first_failure = sm.state.first_failure_at or datetime.now(UTC).isoformat()
    try:
        outage_s = (datetime.now(UTC) - datetime.fromisoformat(first_failure)).total_seconds()
    except (ValueError, TypeError):
        outage_s = 0.0
    write_diagnosis_result(diagnosis, config, outage_duration_s=outage_s)

    # Track CC availability state
    if diagnosis.source == "cc_unavailable":
        sm.set_cc_unavailable()
        sm.record_cc_unavailable_alert()
        logger.warning("CC unavailable — Guardian in alert-only mode")
    elif diagnosis.source == "cc":
        if sm.state.cc_unavailable_since:
            logger.info("CC recovered — resuming intelligent diagnosis")
        sm.clear_cc_unavailable()

    # CC-driven recovery: if CC already resolved the issue, verify and report
    if diagnosis.outcome == "resolved":
        logger.info("CC resolved the issue — verifying recovery")
        await _handle_cc_resolved(config, sm, dispatcher, diagnosis, recovery_engine)
        return

    sm.set_confirmed_dead()

    await _execute_recovery_with_approval(
        config, sm, dispatcher, recovery_engine, diagnosis,
    )


async def _handle_cc_resolved(
    config: GuardianConfig,
    sm: ConfirmationStateMachine,
    dispatcher: AlertDispatcher,
    diagnosis: object,
    recovery_engine: RecoveryEngine | None = None,
) -> None:
    """FIREWALL: CC must never auto-resolve under propose-only mode.

    Under the propose-only redesign, CC investigates and PROPOSES — it never
    executes recovery, so `outcome` should always be "proposed" and this
    handler should never be reached. If CC ever returns `outcome == "resolved"`
    anyway (a prompt regression, a stale response, or CC ignoring the
    instruction and acting on its own), we MUST NOT silently confirm a
    recovery we did not authorize. Instead we log a warning and route through
    the human approval gate like any other diagnosis.
    """
    logger.warning(
        "CC reported resolved under propose-only mode — routing to approval "
        "gate (CC must not self-resolve; treating as an unauthorized claim)",
    )

    if recovery_engine is not None:
        # Ensure state is CONFIRMED_DEAD before the approval flow — may still
        # be in SURVEYING if called from _proceed_to_diagnosis.
        if sm.current_state != GuardianState.CONFIRMED_DEAD:
            sm.set_confirmed_dead()
        await _execute_recovery_with_approval(
            config, sm, dispatcher, recovery_engine, diagnosis,
        )
        return

    # Defensive: callers always pass recovery_engine, but never exit passively.
    actions_str = (
        ", ".join(diagnosis.actions_taken) if diagnosis.actions_taken else "unknown"
    )
    cname = config.container_name
    await dispatcher.send(Alert(
        severity=AlertSeverity.CRITICAL,
        title="Genesis down — CC claimed resolved (no approval pipeline)",
        body=(
            f"CC diagnosed: {diagnosis.likely_cause}\n"
            f"CC reported steps: {actions_str}\n"
            "CC claimed 'resolved' under propose-only mode — NOT trusted.\n"
            "Approval-gated recovery pipeline unavailable.\n\n"
            "IMMEDIATE ACTION REQUIRED:\n"
            "1. SSH to host VM\n"
            "2. Check Guardian log: ~/.local/state/genesis-guardian/guardian.log\n"
            "3. Review latest diagnosis: ls -t "
            "~/.local/state/genesis-guardian/shared/findings/ | head -1\n"
            f"4. Manual restart: incus exec {cname} -- "
            f"su - ubuntu -c 'systemctl --user restart genesis-server'"
        ),
    ))


async def _handle_confirmed_dead(
    config: GuardianConfig,
    sm: ConfirmationStateMachine,
    dispatcher: AlertDispatcher,
    diagnosis_engine: DiagnosisEngine,
    recovery_engine: RecoveryEngine,
    after_action: bool = False,
) -> None:
    """Handle confirmed dead state — re-diagnose and attempt recovery."""
    # GUARD-R2-01: alert once per down-episode. If we already notified the user
    # this episode, stay quiet — no re-diagnosis (the expensive Opus run), no
    # recovery retry, no re-alert — until genuine recovery (which clears the flag
    # and sends a single "restored" ping). Recovery detection is unaffected: it
    # happens in state_machine.process() via the cheap signal probes, not here.
    # One exception: ``after_action``, the next decision after an action that
    # ran with a `live` drop attempt (#2978), so a drop's outcome never goes silent.
    # B2: an episode waiting for update.lock on `live` reads the lock instead.
    waiting = sm.state.waiting_on_update_lock is True
    # A Gate 1 prompt a killed run left open (#5348) re-attaches here: falling
    # through to a fresh diagnosis and _execute_recovery_with_approval waits
    # on that same prompt instead of staying quiet until an auto-reset sends
    # a new one whose earlier replies would be missed. A prompt recorded for
    # a different Telegram destination falls through the same way, and
    # _gate_to_wait then issues a fresh prompt instead of reusing its id
    # in this chat (#5348).
    reattach = sm.open_gate(_GATE1_LABEL) is not None
    # A Gate 2 prompt a killed run left open, its Gate 1 already answered and
    # gone (#5348): never re-used (its approval named an earlier diagnosis's
    # action), and not a reason to stay quiet either — retire it (buttons
    # off, owner told) and fall through to a fresh diagnosis from Gate 1
    # below. Off the update.lock wait: that flow owns its ticks via
    # _wait_tick (which retires open prompts itself when the wait reopens).
    gate2_orphan = (
        not waiting and not reattach and sm.open_gate(_GATE2_LABEL) is not None
    )
    # Gate 1 approved, then the run was killed during the between-gates
    # diagnosis (#5348): the continuation checkpoint _wait_for_gate_keyword
    # persisted before removing Gate 1's record is all that remains —
    # down_alert_sent set, no open prompt. Resumable, not quiet: fall through
    # to a fresh diagnosis and a fresh Gate 1 (never the closed prompt's
    # approval carried silently into Gate 2). Off the update.lock wait,
    # whose ticks own this episode (_wait_tick reopens it explicitly).
    between_gates = (
        not waiting and not reattach and sm.gate1_approval_pending()
    )
    if gate2_orphan:
        await _retire_open_gates(
            sm, _find_telegram_channel(dispatcher), only_label=_GATE2_LABEL,
        )
    # Snapshot before the wait tick: it can clear the flag itself (a frozen
    # gate that recovered, a reopen), and this tick then ends either way.
    down_at_entry = sm.state.down_alert_sent
    waiting_tick = False
    if waiting and not reattach:
        waiting_tick = await _wait_tick(config, sm, dispatcher, recovery_engine)
    if (
        down_at_entry and not after_action and not reattach and not waiting_tick
        and not gate2_orphan and not between_gates
    ):
        logger.info(
            "Down alert already sent this episode — staying quiet until recovery "
            "(no re-diagnosis/re-alert)",
        )
        return
    # First handler for this episode (e.g. reached CONFIRMED_DEAD via the
    # self-heal-escalation path that skips _proceed_to_diagnosis): own it now so
    # the next tick skips.
    sm.mark_down_alert_sent()

    try:
        diagnostic = await collect_diagnostics(config, _drop_attempt(config, sm))
        signal_summary = json.dumps(sm.state.signal_history[-5:], indent=2)
        diagnosis = await diagnosis_engine.diagnose(diagnostic, signal_summary)
    except Exception:
        # Diagnosis failed before any alert fired — un-mark so the next tick
        # retries instead of silently muting this episode.
        sm.clear_down_alert_sent()
        raise

    # Everything after the diagnosis runs under the after-action alert below.
    try:
        # Persist re-diagnosis to shared mount
        first_failure = sm.state.first_failure_at or datetime.now(UTC).isoformat()
        try:
            outage_s = (datetime.now(UTC) - datetime.fromisoformat(first_failure)).total_seconds()
        except (ValueError, TypeError):
            outage_s = 0.0
        write_diagnosis_result(diagnosis, config, outage_duration_s=outage_s)

        # Track CC availability transitions
        if diagnosis.source == "cc_unavailable":
            sm.set_cc_unavailable()
            sm.record_cc_unavailable_alert()
            logger.warning(
                "CC unavailable — routing through approval gate with fallback diagnosis",
            )
            # Don't return early — fall through to approval gate. The approval
            # server blocks for token_expiry_s (default 86400s = 24h), and the
            # Guardian is a oneshot service so the timer won't overlap. This
            # effectively throttles to one approval cycle per token_expiry_s.
            # NOTE: if token_expiry_s is changed, this implicit throttle changes too.
        elif diagnosis.source == "cc":
            if sm.state.cc_unavailable_since:
                logger.info("CC recovered — proceeding with CC diagnosis")
            sm.clear_cc_unavailable()

        # CC-driven recovery: if CC already resolved, verify and report
        if diagnosis.outcome == "resolved":
            logger.info("CC resolved the issue on re-diagnosis — verifying")
            await _handle_cc_resolved(config, sm, dispatcher, diagnosis, recovery_engine)
            return

        diagnosis = _escalated_if_spent(sm, diagnosis)

        await _execute_recovery_with_approval(
            config, sm, dispatcher, recovery_engine, diagnosis,
        )
    except Exception:
        # The latch stays set (clearing it would re-prompt every tick), so this
        # is the owner's one word that the decision after the action broke.
        if after_action:
            await dispatcher.send(Alert(
                severity=AlertSeverity.CRITICAL,
                title="Genesis down — the decision after a recovery action failed",
                body=(
                    "The Guardian's approval flow raised after a recovery action on `live`; "
                    "it prompts nothing more this episode unless the episode auto-resets. "
                    "See the Guardian log."
                ),
            ))
        raise


async def _wait_tick(
    config: GuardianConfig,
    sm: ConfirmationStateMachine,
    dispatcher: AlertDispatcher,
    recovery_engine: RecoveryEngine,
) -> bool:
    """One tick of a wait for update.lock (B2): True reopens the episode (lock
    free, or the container stopped) into a fresh diagnosis and both gates.
    Held: an alert every 2 h, nothing restarted. Unreadable on a running
    container: the frozen gate every 2 h, or the restart an earlier APPROVE
    kept through its backoff. Flag off or off `live`: the wait ends and main's
    quiet latch applies (SF4)."""
    from genesis.guardian.recovery import container_on_live

    cname = config.container_name
    state, who, inode = (
        await live_drop.lock_state(cname) if config.recovery.live_engine else ("", "", "")
    )
    if not state or not await container_on_live(cname):  # G: before any reopen
        await _drop_kept(sm, dispatcher, "the Guardian no longer waits on `live`")
        if sm.state.open_gates:
            await _retire_open_gates(sm, _find_telegram_channel(dispatcher))
        sm.end_wait()
        return False
    status = await live_drop.container_status(cname) if state == live_drop.UNREADABLE else ""
    if state == live_drop.FREE or status == "stopped":
        logger.info("update.lock is free or the container stopped: reopening this episode")
        await _drop_kept(
            sm, dispatcher, "update.lock now reads free (or the container stopped), so the "
            "Guardian diagnoses again and asks you again",
        )
        # A frozen prompt a killed run left open is superseded by the reopen
        # (#5348): buttons off and owner told before its record is cleared.
        if sm.state.open_gates:
            await _retire_open_gates(sm, _find_telegram_channel(dispatcher))
        sm.clear_down_alert_sent()
        return True
    kept = ""
    if sm.state.frozen_approved_at is not None:
        done, kept = await _kept_approval(config, sm, dispatcher, recovery_engine, state)
        if done:
            return False
    # An unreadable lock's first gate in this wait is due at once, even when the
    # wait began held (owner ruling 91998f4f); after it, every 2 h, flips or not.
    if state == live_drop.UNREADABLE:
        # A frozen prompt a killed run left open is due at once (#5348): this
        # tick re-attaches and waits on it, rather than leaving its replies
        # unread until the next 2 h re-alert.
        due = sm.open_gate(_FROZEN_LABEL) is not None or sm.gate_due(_GATE_RETRY_S) or (
            sm.state.frozen_gate_sent and sm.realert_due(live_drop.WAIT_REALERT_S)
        )
    else:
        due = sm.realert_due(live_drop.WAIT_REALERT_S)
    if not due:
        return False
    hours = _waited(sm)
    hint = await live_drop.host_hint(cname, inode)
    if state == live_drop.UNREADABLE and kept:  # 953ca5ee: re-alerted, never asked again
        await live_drop.send_wait_alert(
            sm, dispatcher, f"Genesis still down — update.lock unreadable for {hours}",
            f"incus reports the container {status or 'in an unknown state'} (not stopped), and "
            "update.lock cannot be read: the Guardian cannot tell whether a deploy is running. "
            + (f"{hint} " if hint else "") + f"{kept} You hear again in 2 h.",
        )
        return False
    if state == live_drop.UNREADABLE:
        return await _frozen_gate(config, sm, dispatcher, recovery_engine, status, hours, hint)
    await live_drop.send_wait_alert(
        sm, dispatcher, f"Genesis still down — the Guardian has waited {hours} for update.lock",
        "update.lock on `live` is held" + (f" ({who})" if who else "") + ". "
        + (f"{hint} " if hint else "") + "The deploy scripts give up waiting for it after 2 h, so the run holding it is likely hung. The "
        "Guardian keeps waiting and restarts nothing on its own: end that run, and it "
        "diagnoses again at the next tick. You hear again in 2 h.",
    )
    return False


#: The frozen gate waits this long for a reply; then the tick ends and the
#: wait goes on (2 h).
_FROZEN_GATE_WAIT_S = 3000.0
#: Gate 1 / Gate 2 waits have no deadline: they end only on the owner's reply
#: or on Genesis recovering (#5348). The unit must therefore not cap the run:
#: config/genesis-guardian.service sets TimeoutStartSec=infinity (pinned
#: against this constant by test_the_unit_allows_the_unbounded_gate_wait).
#: Shortening this wait to fit a unit timeout would instead end an unanswered
#: outage unrecovered.
_GATE_WAIT_DEADLINE_S: float | None = None
#: Labels of the approval gates, as recorded in the state machine's open
#: gates: a later run re-attaches to its own label's still-open prompt.
_GATE1_LABEL = "Gate 1 (investigate)"
_GATE2_LABEL = "Gate 2 (action)"
_FROZEN_LABEL = "frozen-lock gate"
#: A frozen gate (or its stand-in) that could not be delivered retries this
#: often, not every tick.
_GATE_RETRY_S = 600.0
#: An APPROVE that met a backoff is kept for the next ticks, never waited out
#: inside this one: the reply can come at _FROZEN_GATE_WAIT_S, and the
#: post-approval path's own exec timeouts bound each step it runs. (This is
#: the kept approval's own bound, not a unit budget: the unit's
#: TimeoutStartSec is infinity since #5348, so nothing here is sized to fit
#: it.) Kept longer than this, it expires and the gate asks again.
_KEPT_APPROVAL_MAX_S = live_drop.WAIT_REALERT_S


def _owner_clock(when: datetime) -> str:
    """``when`` as the owner reads it ("9:40 PM JST"), in the user timezone
    the deletion window also resolves on the host (genesis.env.user_timezone(),
    imported lazily; UTC, so labelled, where none can be resolved)."""
    from genesis.guardian.deletion_window import _resolve_tz

    tz, _name, _source = _resolve_tz(None)
    return when.astimezone(tz).strftime("%I:%M %p %Z").lstrip("0")


def _waited(sm: ConfirmationStateMachine) -> str:
    waited = sm.waited_s()
    return f"{waited / 3600:.1f} h" if waited is not None else "an unknown time"


def _frozen_restart_diagnosis(hours: str):
    from genesis.guardian.diagnosis import DiagnosisResult, RecoveryAction

    return DiagnosisResult(
        likely_cause=f"update.lock unreadable on `live` for {hours}; the owner approved a "
        "container restart", confidence_pct=0, evidence=[],
        recommended_action=RecoveryAction.RESTART_CONTAINER,
    )


async def _drop_kept(sm: ConfirmationStateMachine, dispatcher, why: str) -> None:
    """A kept frozen-gate approval that no longer stands: removed, and said."""
    if sm.take_approval() is None:
        return
    sm.persist()
    channel = _find_telegram_channel(dispatcher)
    if channel is not None:
        await channel.send_text(
            f"Your kept approval of a container restart is dropped, nothing was run: {why}."
        )


async def _kept_approval(
    config, sm, dispatcher, recovery_engine, state: str
) -> tuple[bool, str]:
    """The tick of a kept APPROVE (c4701689631): (True, "") when it was acted
    on now; else the wait's own cadence applies (owner ruling 953ca5ee: a kept
    approval never pauses the 2 h re-alert), with the sentence its re-alert
    adds while the backoff still holds it, or "" once it was dropped (said)."""
    from genesis.guardian.diagnosis import RecoveryAction

    channel = _find_telegram_channel(dispatcher)
    age = sm.kept_approval_s()
    wait_s = sm.recovery_backoff_remaining_s(RecoveryAction.RESTART_CONTAINER.value)
    if state == live_drop.HELD:
        why = "update.lock now reads held (a deploy is running)"
    elif age is None or age > _KEPT_APPROVAL_MAX_S:
        why = "it expired (kept over 2 h); the Guardian asks again"
    elif wait_s == float("inf"):
        why = "the recovery budget is spent"
    elif channel is None:
        why = "no Telegram channel is left to report on it"
    else:
        if wait_s > 0:
            at = _owner_clock(datetime.now(UTC) + timedelta(seconds=wait_s))
            return False, (
                "Your approved container restart is waiting for the recovery cooldown "
                f"and runs at about {at} (in about "
                f"{max(1, round(wait_s / 60))} min), unless Genesis is back, the Guardian "
                "stands down, or update.lock no longer reads unreadable."
            )
        since = sm.take_approval()
        await _frozen_restart(config, sm, recovery_engine, channel, _waited(sm), since)
        return True, ""
    await _drop_kept(sm, dispatcher, why)
    return False, ""


def _stood_down(config: GuardianConfig, snapshot) -> bool:
    """The tick's own stand-downs (run_check) and Genesis's pause."""
    return bool(
        snapshot.pause_state.paused
        or Path(config.maintenance_file).exists()
        or _gateway_pause_active(config)
    )


async def _approval_verdict(config) -> tuple[str, object]:
    """After an APPROVE, before any action runs (Gate 2, its deferred wait and
    the frozen gate; owner rulings eb751244, b5dff1b1): signals read again, and
    the verdict with the snapshot it came from. A stand-down (maintenance,
    gateway pause, Genesis paused) holds it ("stood_down"), and a healthy
    Genesis (all_alive, the predicate process() and the deferred wait use; the
    gate wait's `not failed_signals` is the same test) stands down
    ("recovered"). Pure: _approval_effects applies it."""
    snapshot = await collect_all_signals(config)
    if _stood_down(config, snapshot):
        return "stood_down", snapshot
    return ("recovered" if snapshot.all_alive else "stands"), snapshot


async def _approval_effects(sm, channel, action: str, verdict: str, snapshot, late=False) -> None:
    """What a verdict other than "stands" does: said, and nothing runs; the
    next check decides. ``late``: judged right before the action (#5058),
    after its "Attempting recovery" alert."""
    if verdict == "expired":
        await channel.send_text(
            f"Your kept approval of {action} expired before it could run (kept over 2 h); "
            "nothing was run, and the Guardian asks again."
        )
        return
    if verdict == "stood_down":
        await channel.send_text(
            f"Approved {action} did not run: Genesis was paused (or the Guardian "
            + ("stood down) just before it started" if late else "stood down) during the wait")
            + " — standing down, no action taken"
        )
        if snapshot.pause_state.paused:
            sm.process(snapshot)  # PAUSED; a stand-down leaves the state as it is
        sm.clear_down_alert_sent()  # nothing ran: the next check decides (as DENY)
        return
    await channel.send_text(
        f"✅ Approved {action} did not run: Genesis recovered on its own before it started — "
        "standing down, no action taken" if late
        else "✅ Genesis recovered on its own — standing down, no action taken"
    )
    sm.process(snapshot)
    sm.clear_down_alert_sent()


async def _approval_stands(config, sm, channel, action: str) -> bool:
    """_approval_verdict, its effects applied: False when nothing may run."""
    verdict, snapshot = await _approval_verdict(config)
    if verdict == "stands":
        return True
    await _approval_effects(sm, channel, action, verdict, snapshot)
    return False


class _LastMoment:
    """execute()'s still_stands for an approved action: the verdict read
    right before it runs, kept so check.py applies its effects once the
    engine has put the state back (SF-1). ``since``: a kept approval's date,
    which expires at _KEPT_APPROVAL_MAX_S (#5099 item 2). A verdict that
    stands reads its failed probes again first: a fast failure is as old as
    the slowest probe and the pause check after it (#5182)."""

    def __init__(
        self, config, since: str | None = None, clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._config, self._since = config, since
        self._clock = clock or (lambda: datetime.now(UTC))
        self.verdict, self.snapshot = "stands", None

    def _expired(self) -> bool:
        if self._since is None:
            return False
        now = self._clock()
        given = _usable(self._since, now)
        return given is None or (now - given).total_seconds() > _KEPT_APPROVAL_MAX_S

    async def __call__(self) -> str:
        if self._expired():
            self.verdict = "expired"
            return self.verdict
        self.verdict, self.snapshot = await _approval_verdict(self._config)
        if self.verdict == "stands":
            # The re-read and the pause read together, so the verdict rests on
            # observations from one window: read one after the other, health
            # could return during the second, or a pause start during the first.
            # What remains is the gap between the faster read ending and the
            # slower one. Both reads catch Exception themselves, so gather never
            # leaves one running after the other raises.
            self.snapshot, pause = await asyncio.gather(
                reread_failed(self._config, self.snapshot), check_pause_state(self._config),
            )
            self.snapshot.pause_state = pause
            if _stood_down(self._config, self.snapshot):  # _approval_verdict's order
                self.verdict = "stood_down"
            elif self.snapshot.all_alive:
                self.verdict = "recovered"
        if self.verdict == "stands" and self._expired():  # the health read takes time
            self.verdict = "expired"
        return self.verdict

    async def apply(self, result, sm, channel, action: str) -> bool:
        """True when ``result`` stood down (its effects now applied)."""
        if getattr(result, "stood_down", False) is not True:
            return False
        await _approval_effects(sm, channel, action, self.verdict, self.snapshot, late=True)
        return True


async def _frozen_gate(config, sm, dispatcher, recovery_engine, status, hours, hint) -> bool:
    """The alert of a wait on an unreadable lock, as an APPROVE gate for a
    container restart, its reply awaited at most _FROZEN_GATE_WAIT_S (a reply
    read after it is not acted on, and said). An APPROVE goes to
    _frozen_restart, which reads every state it was given on again."""
    from genesis.guardian.diagnosis import RecoveryAction

    restart = _frozen_restart_diagnosis(hours)
    title = f"Genesis still down — update.lock unreadable for {hours}"
    channel = _find_telegram_channel(dispatcher)
    if _escalated_if_spent(sm, restart).recommended_action == RecoveryAction.ESCALATE:  # SF5
        # No prompt for an action that cannot run, including one a killed run
        # left open (#5348): buttons off, owner told, before the plain alert.
        await _retire_open_gates(sm, channel)
        await live_drop.send_wait_alert(
            sm, dispatcher, title, "The recovery budget is spent, so the Guardian cannot "
            "restart the container: manual intervention needed. It keeps waiting.",
            frozen=True,  # this wait's gate: the next in 2 h, never every tick
        )
        return False
    base = (
        f"incus reports the container {status or 'in an unknown state'} (not stopped), and "
        "update.lock cannot be read: the Guardian cannot tell whether a deploy is running. "
        + (f"{hint} " if hint else "")
        + "A restart during a deploy is healed by the boot repair, where one is installed "
        "(#3492)."
    )
    body = base + (
        " Tap Approve (or reply APPROVE) within about 1 h to restart the container; "
        "Deny, or no answer, keeps waiting, and the Guardian asks again in 2 h."
    )
    plain = base + (
        " The approval prompt could not be sent; the Guardian keeps waiting and tries again."
        if channel is not None
        else " No Telegram channel can read an approval reply; the Guardian keeps waiting."
    )
    # A frozen prompt a killed run left open is waited on again (#5348): no
    # new prompt is sent, so a reply to the earlier message is honoured —
    # but only for the REST of the window that prompt stated (~1 h from when
    # it was sent, recorded with it), never a fresh window from this run:
    # an APPROVE to an expired prompt takes the late/no-action path, not a
    # restart. No recorded expiry means the window cannot be proven, so the
    # prompt is retired the same way.
    gate = sm.open_gate(_FROZEN_LABEL)
    deadline_s = _FROZEN_GATE_WAIT_S
    deadline_at: float | None = None  # absolute (loop monotonic), re-attach only
    if (
        gate is not None and channel is not None
        and _gate_destination_differs(sm, _FROZEN_LABEL, channel)
    ):
        # Recorded for another Telegram destination (#5348): its id in this
        # chat may be an unrelated message, so it is dropped from the record
        # (not closed here, not remembered stale) and a fresh frozen prompt
        # goes out below instead of waiting on the old id.
        logger.warning(
            "Dropping frozen-lock prompt recorded for another Telegram "
            "destination — issuing a fresh prompt"
        )
        sm.retire_open_gate(_FROZEN_LABEL, remember_stale=False)
        sm.persist()
        gate = None
    if gate is not None and channel is not None:
        remaining = sm.open_gate_remaining_s(_FROZEN_LABEL)
        if remaining is None or remaining <= 0:
            await _retire_open_gates(
                sm, channel, only_label=_FROZEN_LABEL,
                text=(
                    "Your earlier frozen-lock approval prompt's window has "
                    "closed, so it is no longer active and a reply to it is "
                    "not acted on; the Guardian keeps waiting and asks again "
                    "in 2 h."
                ),
            )
            return False
        # Fix the absolute end BEFORE the awaited Telegram calls below: it is
        # the prompt's own expiry, not "remaining from whenever those calls
        # finish" — a slow send must eat the window, never extend it.
        deadline_at = asyncio.get_running_loop().time() + remaining
        await _retire_open_gates(sm, channel, keep_label=_FROZEN_LABEL)
        await channel.send_text(_REATTACHED_GATE_TEXT)
        if asyncio.get_running_loop().time() >= deadline_at:
            await _retire_open_gates(
                sm, channel, only_label=_FROZEN_LABEL,
                text=(
                    "Your earlier frozen-lock approval prompt's window has "
                    "closed, so it is no longer active and a reply to it is "
                    "not acted on; the Guardian keeps waiting and asks again "
                    "in 2 h."
                ),
            )
            return False
        deadline_s = deadline_at - asyncio.get_running_loop().time()
    else:
        if gate is not None:  # open, but no channel left to wait on it
            await _retire_open_gates(sm, channel)
        gate = await live_drop.send_wait_alert(
            sm, dispatcher, title, body, gate=channel, plain=plain
        )
        if channel is None or gate is None:
            return False
        expires_at = (
            datetime.now(UTC) + timedelta(seconds=_FROZEN_GATE_WAIT_S)
        ).isoformat()
        sm.record_open_gate(
            _FROZEN_LABEL, gate, expires_at=expires_at,
            destination=_channel_gate_destination(channel),
        )
        if not sm.persist():
            # Undurable prompt: close it and report it inactive rather than
            # waiting on buttons a kill would orphan, and take the
            # delivery-retry path (a gate attempt, retried after
            # _GATE_RETRY_S) instead of stamping this wait's gate as sent.
            await channel.close_gate(gate)
            sm.finish_open_gate(_FROZEN_LABEL, gate)
            sm.state.frozen_gate_sent = False
            sm.stamp_gate_attempt()
            sm.persist()
            await channel.send_text(
                "That frozen-lock approval prompt is no longer active: it "
                "could not be recorded, so nothing is waiting on it. The "
                "Guardian keeps waiting and tries again."
            )
            return False
        await _retire_open_gates(sm, channel, keep_label=_FROZEN_LABEL)
    kw = await _wait_for_gate_keyword(
        config, sm, dispatcher, channel, gate, _FROZEN_LABEL, deadline_s=deadline_s,
        deadline_at=deadline_at,
    )
    if kw is None:  # no reply in time: the wait goes on, its next gate in 2 h
        return False
    if kw == "__LATE__":  # c4701698294
        await channel.send_text(
            "Your reply came after the approval window closed, so it is not acted on; the "
            "Guardian keeps waiting and asks again in 2 h."
        )
    elif kw == "__RECOVERED__":
        await channel.send_text("✅ Genesis recovered on its own — standing down, no action taken")
        sm.process(await collect_all_signals(config))
        sm.clear_down_alert_sent()
    elif kw != "APPROVE":
        await channel.send_text("Not restarted; the Guardian keeps waiting and asks again in 2 h.")
    else:
        await _frozen_restart(config, sm, recovery_engine, channel, hours)
    return False


async def _frozen_restart(config, sm, recovery_engine, channel, hours: str, since=None) -> None:
    """A frozen-gate APPROVE, given now or kept from an earlier tick (dated
    ``since``): every state it was given on is read again before it acts. A
    stand-down or a healthy Genesis holds it; a free lock or a stopped
    container, or a checkout no longer on `live` (c4701698285), declines it and
    the next tick decides afresh; a held lock refuses it (execute). Held by the
    backoff, it is kept for the first tick after it, never asked again."""
    from genesis.guardian.recovery import container_on_live

    if not await _approval_stands(config, sm, channel, "RESTART_CONTAINER"):
        return
    cname = config.container_name
    state, _who, _inode = await live_drop.lock_state(cname)
    stopped = state == live_drop.UNREADABLE and (
        await live_drop.container_status(cname) == "stopped"
    )
    if state == live_drop.FREE or stopped:
        await channel.send_text(
            "update.lock now reads free (or the container stopped), so the approval is "
            "not acted on: the Guardian diagnoses again at the next check and asks you again."
        )
        sm.clear_down_alert_sent()  # the next tick reopens, with its full time budget
        return
    if state == live_drop.UNREADABLE and not await container_on_live(cname):
        await channel.send_text(
            "The checkout is no longer on `live`, so the approval (given for an unreadable "
            "update.lock on `live`) is not acted on: the Guardian diagnoses again at the next "
            "check and asks you again."
        )
        sm.clear_down_alert_sent()
        return
    restart = _frozen_restart_diagnosis(hours)
    last = _LastMoment(config, since)
    result = await recovery_engine.execute(
        restart, owner_approved_unreadable=True, still_stands=last,
    )
    if await last.apply(result, sm, channel, "RESTART_CONTAINER"):
        return
    if getattr(result, "deferred", False) is True:
        sm.keep_approval(since)
        sm.persist()
        await channel.send_text(
            f"Approved RESTART_CONTAINER did not run yet: {result.detail}. Your approval is "
            "kept: the Guardian runs it at the first check after that, unless Genesis is back, "
            "the Guardian stands down, or update.lock no longer reads unreadable."
        )


def _escalated_if_spent(sm: ConfirmationStateMachine, diagnosis: object) -> object:
    """The proposal as ESCALATE when its action's own budget is spent (#5007),
    before a gate asks the owner to approve an action that cannot run."""
    from dataclasses import replace

    from genesis.guardian.diagnosis import RecoveryAction

    action = getattr(diagnosis.recommended_action, "value", diagnosis.recommended_action)
    if action == "ESCALATE" or not sm.should_escalate(str(action)):
        return diagnosis
    return replace(
        diagnosis,
        recommended_action=RecoveryAction.ESCALATE,
        reasoning=f"Max recovery attempts for {action} (main {sm.state.recovery_attempts}, "
                  f"IO_TRIAGE {sm.state.io_triage_attempts}) exceeded. " + diagnosis.reasoning,
    )


#: The longest backoff a deferred approved action is waited out for inside the
#: tick (#5007). With the default budgets the waits that occur are 100 s and
#: 300 s (main ladder) and 30-240 s (IO_TRIAGE); the cap is this wait's own
#: bound (not sized to the unit, whose TimeoutStartSec is infinity since
#: #5348), so a raised max_escalations cannot make one tick wait it out.
#: Longer is reported as not run.
_DEFERRED_WAIT_MAX_S = 900.0


def _find_telegram_channel(
    dispatcher: AlertDispatcher,
) -> TelegramAlertChannel | None:
    """Locate the TelegramAlertChannel held by the dispatcher, if any.

    The dispatcher owns its channel list (`_channels`). The keyword-approval
    gate needs the Telegram channel directly to send a button prompt and
    long-poll getUpdates for the reply. Returns None when no Telegram channel
    is configured (alerts-only / journal-only mode).
    """
    for channel in dispatcher._channels:
        if isinstance(channel, TelegramAlertChannel):
            return channel
    return None


# Liveness heartbeat cadence for the blocking approval wait. The Guardian is a
# oneshot service with no other instance, so the wait can be long; we log a
# liveness line roughly every this-many seconds so journald shows the wait is
# alive (not hung) without spamming.
_APPROVAL_LIVENESS_LOG_S = 1800  # ~30 min
# Backoff between getUpdates long-poll windows when a 409 Conflict occurs (the
# main bot is contending for the token). Short — we want to retry the gate, but
# not hot-loop on the contended endpoint.
_APPROVAL_CONFLICT_BACKOFF_S = 5
# Consecutive 409s before we surface a "can't confirm Genesis is down" alert.
_APPROVAL_CONFLICT_ALERT_THRESHOLD = 3

#: Said when a later run re-attaches to a prompt a killed run sent (#5348):
#: that earlier message is the one being waited on, buttons and all.
_REATTACHED_GATE_TEXT = (
    "The Guardian restarted while waiting for your answer. Your earlier "
    "approval prompt is still open: tap Approve or Deny, or reply APPROVE "
    "or DENY, to that message."
)


def _channel_gate_destination(channel) -> str | None:
    """The bot/chat fingerprint of ``channel`` (telegram.py gate_destination),
    or None for a channel that carries none (no channel, a test double): a
    prompt recorded with a destination cannot be matched to it."""
    if channel is None:
        return None
    destination = getattr(channel, "gate_destination", None)
    return destination if isinstance(destination, str) and destination else None


def _gate_destination_differs(sm, label: str, channel) -> bool:
    """True when ``label``'s open prompt was NOT sent to ``channel``'s
    destination (#5348): message ids are per chat, so the id must never be
    waited on, closed, or answered in a different chat — where an unrelated
    message may carry it and a reply to it could supply an approval. Both
    destinations absent (a test double) is no evidence of a change."""
    recorded = sm.open_gate_destination(label)
    current = _channel_gate_destination(channel)
    if recorded is None and current is None:
        return False
    return recorded != current


async def _retire_open_gates(
    sm, channel, keep_label: str | None = None, only_label: str | None = None,
    text: str | None = None,
) -> None:
    """Still-open prompts are no longer active (#5348): buttons off, the
    owner told in one message, ids remembered as stale so a typed reply to
    one is answered too. Retires every open gate except ``keep_label``, or
    only ``only_label`` when given (one gate's prompt alone is being taken
    out of circulation, e.g. an expired frozen gate or a leftover Gate 2).
    ``text`` replaces the generic telling when the reason matters (an
    elapsed window reads differently from a superseded prompt). With no
    channel the records are still cleared (nothing can be closed or said).

    A prompt recorded for a DIFFERENT destination than ``channel``'s is only
    dropped from the record: closing it here would edit an unrelated message
    in this chat, and remembering its id as stale would let a reply to that
    unrelated message read as an answer to the old prompt (#5348)."""
    retired: list[tuple[str, int]] = []
    dropped = False
    for label in list(sm.state.open_gates):
        if only_label is not None and label != only_label:
            continue
        if label == keep_label:
            continue
        if _gate_destination_differs(sm, label, channel):
            logger.warning(
                "Dropping Gate prompt %s recorded for another Telegram "
                "destination — not closing it in this chat", label,
            )
            sm.retire_open_gate(label, remember_stale=False)
            dropped = True
            continue
        msg_id = sm.retire_open_gate(label)
        if msg_id is not None:
            retired.append((label, msg_id))
    if not retired:
        if dropped:
            sm.persist()
        return
    sm.persist()
    if channel is None:
        return
    for _label, msg_id in retired:
        await channel.close_gate(msg_id)
    if text is None:
        names = ", ".join(label for label, _msg_id in retired)
        text = (
            f"An earlier Guardian approval prompt ({names}) is no longer active. "
            "Please answer the latest prompt instead."
        )
    await channel.send_text(text)


async def _gate_to_wait(
    sm, channel, label: str, text: str, reuse: bool = True,
) -> int | None:
    """The gate prompt to wait on for ``label`` (#5348): a still-open prompt
    a killed run left is re-used (no new prompt, its buttons still live, and
    the owner told it is the one being waited on); otherwise ``text`` is sent
    and recorded+persisted before the wait, and any other label's open prompt
    is retired as no longer active.

    ``reuse=False`` (Gate 2): a leftover prompt is NEVER waited on — retired
    (buttons off, owner told) before the fresh ``text`` goes out, because an
    approval must match the exact action this run will execute and a fresh
    diagnosis can propose a different one than the earlier prompt described.

    None when the send failed, or when the sent prompt could not be
    persisted: waiting on a prompt a kill would lose from disk leaves live
    buttons nothing reads, so it is closed and reported inactive instead and
    the caller takes its delivery-retry path.

    A leftover prompt recorded for a different Telegram destination (the
    chat/bot changed while it was open, #5348) is never waited on either:
    message ids are per chat, so that id in this chat may be an unrelated
    message whose reply must not supply an approval. It is dropped from the
    record (not closed here, not remembered stale) and ``text`` goes out
    fresh in this channel instead."""
    existing = sm.open_gate(label)
    if existing is not None and reuse and not _gate_destination_differs(sm, label, channel):
        # This wait supersedes any between-gates continuation (#5348).
        sm.clear_gate1_approved_pending()
        await _retire_open_gates(sm, channel, keep_label=label)
        sm.persist()
        await channel.send_text(_REATTACHED_GATE_TEXT)
        return existing
    if existing is not None:
        await _retire_open_gates(sm, channel, only_label=label)
    msg_id = await channel.send_gate(text)
    if msg_id is None:
        return None
    sm.record_open_gate(
        label, msg_id, destination=_channel_gate_destination(channel),
    )
    if label in (_GATE1_LABEL, _GATE2_LABEL):
        # A fresh Gate 1/Gate 2 prompt supersedes the between-gates
        # continuation, in the same checkpoint that records the prompt.
        sm.clear_gate1_approved_pending()
    if not sm.persist():
        await channel.close_gate(msg_id)
        sm.finish_open_gate(label, msg_id)
        await channel.send_text(
            "That Guardian approval prompt is no longer active: it could not "
            "be recorded, so nothing is waiting on it. The Guardian will ask "
            "again."
        )
        return None
    await _retire_open_gates(sm, channel, keep_label=label)
    return msg_id


def _gate_ids(gate_msg_id: int | Iterable[int]) -> tuple[int, ...]:
    """The prompt ids a wait accepts: one, or several when a later run waits
    on an earlier run's still-open prompt as well as its own (#5348)."""
    if isinstance(gate_msg_id, int):
        return (gate_msg_id,)
    return tuple(dict.fromkeys(gate_msg_id))


async def _wait_for_gate_keyword(
    config: GuardianConfig,
    sm: ConfirmationStateMachine,
    dispatcher: AlertDispatcher,
    telegram_channel: TelegramAlertChannel,
    gate_msg_id: int | Iterable[int],
    gate_label: str,
    deadline_s: float | None = None,
    deadline_at: float | None = None,
) -> str | None:
    """Block until the user taps Approve/Deny on the gate message (or replies
    APPROVE/DENY to it), then remove its buttons.

    Accepts a tap/reply to any of ``gate_msg_id``'s ids: a later run waiting
    on an earlier run's still-open prompt for this gate (#5348). A first
    answer to a stale prompt of this episode is said to be no longer active
    and the wait goes on. Self-cancels (returns "__RECOVERED__") if health
    returns on its own while waiting — no fixed timeout unless ``deadline_s``
    bounds one (the frozen gate). Returns "APPROVE", "DENY", or "__RECOVERED__".

    On each loop iteration:
      1. Re-check health — if recovered, the caller stands down (no action).
      2. Long-poll getUpdates for a tap on, or a reply to, a gate id.
      3. On 409 Conflict, count it; after N consecutive, alert that the main
         bot appears alive (can't confirm Genesis is down), then back off.
    """
    gate_ids = _gate_ids(gate_msg_id)
    result: str | None = None
    try:
        result = await _gate_wait_loop(
            config, sm, dispatcher, telegram_channel, gate_ids, gate_label, deadline_s,
            deadline_at,
        )
        return result
    finally:
        if result == "APPROVE" and gate_label == _GATE1_LABEL:
            # Between-gates continuation (#5348): persisted BEFORE Gate 1's
            # open record is removed below, so a kill during the ensuing
            # diagnosis (when the last open prompt is already gone and
            # down_alert_sent is set) still leaves a resumable episode —
            # the next run restarts the approval flow instead of staying
            # quiet until an auto-reset. A kill between this checkpoint and
            # the removal leaves both records, and the still-open Gate 1
            # prompt takes precedence (re-attach, owner answers again).
            sm.mark_gate1_approved_pending()
            sm.persist()
        # The buttons go once the wait ends, however it ends (an answer, the
        # deadline, Genesis recovering on its own), so no tap is left that
        # nothing will read. The ids are remembered as this episode's stale
        # prompts (#5348), so a late typed reply to one is answered.
        for msg_id in gate_ids:
            await telegram_channel.close_gate(msg_id)
            sm.finish_open_gate(gate_label, msg_id)
        sm.persist()


async def _gate_wait_loop(
    config: GuardianConfig,
    sm: ConfirmationStateMachine,
    dispatcher: AlertDispatcher,
    telegram_channel: TelegramAlertChannel,
    gate_ids: tuple[int, ...],
    gate_label: str,
    deadline_s: float | None,
    deadline_at: float | None = None,
) -> str | None:
    keywords = frozenset({"APPROVE", "DENY"})
    stale_ids = sm.stale_gate_ids(excluding=gate_ids)
    # An absolute deadline (the frozen gate re-attached to a killed run's
    # prompt, #5348) wins over a duration: it was fixed at the prompt's own
    # expiry, so time spent in awaits before this loop eats the window
    # instead of re-arming it from whenever the loop starts.
    has_deadline = deadline_s is not None or deadline_at is not None
    loop = asyncio.get_running_loop()
    end = deadline_at if deadline_at is not None else loop.time() + (deadline_s or 0.0)
    consecutive_conflicts = 0
    waited_s = 0.0
    last_liveness_log = 0.0

    while True:
        # A deadline (the frozen gate) holds on every path, 409s included.
        if has_deadline and loop.time() >= end:
            return None
        # 1. Self-cancel on genuine recovery (no fixed timeout — only health
        #    recovery ends the wait, per spec).
        recheck = await collect_all_signals(config)
        if not recheck.failed_signals:
            return "__RECOVERED__"

        # 2. Long-poll for a reply keyword (blocks server-side ~25s), to any
        #    of this wait's gate ids; stale ids are reported, not acted on.
        kw = await telegram_channel.poll_for_keyword(gate_ids, keywords, 25, stale_ids)

        if kw == CONFLICT_SENTINEL:
            consecutive_conflicts += 1
            logger.warning(
                "getUpdates 409 Conflict at %s gate (consecutive=%d) — main bot "
                "is polling the same token",
                gate_label, consecutive_conflicts,
            )
            if consecutive_conflicts >= _APPROVAL_CONFLICT_ALERT_THRESHOLD:
                await dispatcher.send(Alert(
                    severity=AlertSeverity.WARNING,
                    title="Cannot confirm main bot is down (getUpdates conflict)",
                    body=(
                        "Guardian is trying to read your Approve/Deny answer, but "
                        "the main Genesis Telegram bot is actively polling the "
                        "same token — which means it may still be alive. Manual "
                        "check needed: verify whether Genesis is actually down "
                        "before approving recovery."
                    ),
                ))
                consecutive_conflicts = 0  # re-arm; don't spam every loop
            await asyncio.sleep(_APPROVAL_CONFLICT_BACKOFF_S)
            waited_s += _APPROVAL_CONFLICT_BACKOFF_S
            continue

        consecutive_conflicts = 0

        if kw == STALE_SENTINEL:
            # Answered a prompt that is no longer this gate (#5348): said,
            # once per stale update (the channel dedups replays), and waited on.
            await telegram_channel.send_text(
                "That earlier Guardian approval prompt is no longer active. "
                "Please answer the current prompt instead."
            )
            continue

        if kw in ("APPROVE", "DENY"):
            # A reply read after the deadline, from a poll begun before it.
            if has_deadline and loop.time() >= end:
                return "__LATE__"
            return kw

        # No reply this window — loop. Account ~25s poll for liveness logging.
        waited_s += 25.0
        if waited_s - last_liveness_log >= _APPROVAL_LIVENESS_LOG_S:
            logger.info(
                "Still awaiting %s approval reply (~%.0f min elapsed, Genesis "
                "still down)",
                gate_label, waited_s / 60.0,
            )
            last_liveness_log = waited_s


#: Telegram refuses a message over 4,096 UTF-16 units of parsed text, and an
#: undelivered Gate 2 runs no recovery.
_GATE2_LIMIT = 4096
_SNAPSHOT_WARNING = (
    "Snapshot rollback also restores saved peer permissions, jobs and consent. "
    "Approving explicitly reauthorizes those saved peers."
)


def _gate2_text(diagnosis: object, snapshot: bool) -> str:
    """Gate 2, deliverable: the identity section (what the approval acts on,
    #2978) whole, and the diagnosis in what remains, marked when cut. Counted on
    the parsed text, where tags drop out and each escape is one character."""
    action = diagnosis.recommended_action.value
    identity = f"{diagnosis.gate2_identity}\n\n" if diagnosis.gate2_identity else ""
    warning = f"{_SNAPSHOT_WARNING}\n\n" if snapshot else ""
    rest = (
        f" ({diagnosis.confidence_pct}%).\nProposed: {action}.\n\n{identity}{warning}"
        "Tap Approve to execute, or Deny (or reply APPROVE or DENY)."
    )
    room = _GATE2_LIMIT - _utf16_units("Diagnosed: " + rest + " … (cut)")
    cause = _cut(diagnosis.likely_cause, max(room, 0))
    return (
        f"Diagnosed: {html_escape(cause)} ({diagnosis.confidence_pct}%).\n"
        f"Proposed: <b>{html_escape(action)}</b>.\n\n{html_escape(identity)}"
        + (f"<b>{_SNAPSHOT_WARNING}</b>\n\n" if snapshot else "")
        + "<b>Tap Approve</b> to execute, or Deny (or reply APPROVE or DENY)."
    )


async def _execute_recovery_with_approval(
    config: GuardianConfig,
    sm: ConfirmationStateMachine,
    dispatcher: AlertDispatcher,
    recovery_engine: RecoveryEngine,
    diagnosis: object,
) -> None:
    """Two-gate, blocking Telegram approval (Approve/Deny buttons, typed reply as backup), then recover.

    Gate everything: nothing recovers before approval. No fixed timeout —
    the wait self-cancels only when health returns on its own.

    Gate 1 (investigate): authorize CC to investigate + propose an action.
    Gate 2 (action): authorize executing the specific proposed action.

    The Guardian is a oneshot service (no concurrent instance), so blocking
    here is safe. The host-side Guardian reads the reply itself via getUpdates.
    """
    from genesis.guardian.diagnosis import RecoveryAction

    diagnosis = await live_drop.hold_for_lock(config, diagnosis)  # C1 (B2): every route
    if diagnosis.recommended_action == RecoveryAction.ESCALATE:
        # ESCALATE is not an automated action — it means "all automated
        # recovery options exhausted, alert the user." No approval gate
        # needed because there's nothing to approve. The recovery engine
        # sends a clear alert asking for manual intervention. A prompt a
        # killed run left open (#5348) is no longer active either: buttons
        # off, owner told, before the escalation goes out.
        if sm.state.open_gates:
            await _retire_open_gates(sm, _find_telegram_channel(dispatcher))
        # No gate will follow this escalation: a between-gates continuation
        # (#5348) is spent here, not left to re-diagnose every tick.
        sm.clear_gate1_approved_pending()
        sm.persist()
        await recovery_engine.execute(diagnosis)
        return

    telegram_channel = _find_telegram_channel(dispatcher)
    if telegram_channel is None:
        # No channel can wait on a prompt a killed run left open (#5348):
        # its record goes, so this does not re-diagnose every tick.
        await _retire_open_gates(sm, None)
        # Likewise a between-gates continuation (#5348): no channel can
        # resume it, and the manual-intervention alert below is this
        # episode's one telling.
        sm.clear_gate1_approved_pending()
        sm.persist()
        # No Telegram channel — we cannot run the keyword-reply gate. Fall
        # back to alerts-only: report that recovery needs manual action.
        # NEVER auto-recover without the approval gate (gate everything).
        logger.warning(
            "No Telegram channel — cannot run keyword-approval gate; "
            "alerting for manual intervention instead of auto-recovering",
        )
        cname = config.container_name
        await dispatcher.send(Alert(
            severity=AlertSeverity.CRITICAL,
            title="Genesis down — approval gate unavailable (no Telegram)",
            body=(
                f"Proposed action: {diagnosis.recommended_action.value}\n"
                f"Cause: {diagnosis.likely_cause}\n"
                f"Confidence: {diagnosis.confidence_pct}%\n\n"
                "Guardian cannot read an approval reply (no Telegram channel "
                "configured) and will NOT auto-recover. Manual action:\n"
                f"1. incus exec {cname} -- su - ubuntu -c "
                f"'systemctl --user restart genesis-server'\n"
                "2. Or re-trigger Guardian: systemctl --user restart "
                "genesis-guardian.timer"
            ),
        ))
        return

    failed_signals = [s.name for s in (await collect_all_signals(config)).failed_signals]
    failed_desc = ", ".join(failed_signals) if failed_signals else "unknown"

    # ── Gate 1: authorize investigation ──────────────────────────────────
    gate1_text = (
        "\U0001f6a8 <b>Genesis down</b> — failed signals: "
        f"{html_escape(failed_desc)}.\n"
        f"Likely: {html_escape(diagnosis.likely_cause)}.\n\n"
        "<b>Tap Approve</b> to authorize recovery, or Deny "
        "(or reply APPROVE or DENY to this message)."
    )
    # A Gate 1 prompt a killed run sent is waited on again (#5348), not resent.
    gate1_msg_id = await _gate_to_wait(sm, telegram_channel, _GATE1_LABEL, gate1_text)
    if gate1_msg_id is None:
        logger.error("Failed to send Gate 1 prompt — cannot run approval gate")
        await dispatcher.send(Alert(
            severity=AlertSeverity.CRITICAL,
            title="Genesis down — could not send approval prompt",
            body=(
                "Guardian could not send the Telegram approval prompt. "
                f"Proposed action: {diagnosis.recommended_action.value}. "
                "No automated recovery performed."
            ),
        ))
        # A FAILED send is not a successful "alert once" — the user never saw a
        # prompt. Clear the episode flag so the next cycle retries delivery
        # rather than going permanently silent on a transient Telegram failure.
        sm.clear_down_alert_sent()
        return

    kw = await _wait_for_gate_keyword(
        config, sm, dispatcher, telegram_channel, gate1_msg_id, _GATE1_LABEL,
        deadline_s=_GATE_WAIT_DEADLINE_S,
    )

    if kw == "__RECOVERED__":
        await telegram_channel.send_text(
            "✅ Genesis recovered on its own — standing down, no action taken"
        )
        snapshot = await collect_all_signals(config)
        sm.process(snapshot)  # transitions toward HEALTHY
        sm.clear_down_alert_sent()  # GUARD-R2-01: episode over (self-recovered)
        return

    if kw == "DENY":
        await telegram_channel.send_text("Recovery denied — no action taken.")
        # Clear the episode flag so the next cycle can re-diagnose fresh.
        sm.clear_down_alert_sent()
        return

    if kw != "APPROVE":
        # Defensive: the wait-loop only returns APPROVE/DENY/__RECOVERED__ today.
        # Never let an unexpected value fall through to recovery execution.
        logger.error("Gate 1 unexpected reply %r — aborting without recovery", kw)
        sm.clear_down_alert_sent()
        return

    # kw == "APPROVE" → proceed to diagnose/propose, then Gate 2.

    # ── Diagnose (propose-only) ───────────────────────────────────────────
    await telegram_channel.send_text("\U0001f50d Diagnosing…")

    diagnosis_engine = DiagnosisEngine(config)
    diagnostic = await collect_diagnostics(config, _drop_attempt(config, sm))
    signal_summary = json.dumps(sm.state.signal_history[-5:], indent=2)
    diagnosis = await diagnosis_engine.diagnose(diagnostic, signal_summary)

    # F.1: REVERT_CODE runs `git stash`/`git revert`, which need healthy, WRITABLE
    # local git. If the container's git is unhealthy (the F.1 outage class — incl. a
    # read-only rootfs that passes reads but fails the writes stash/revert need), a
    # revert is doomed. Redirect the PROPOSAL to SNAPSHOT_ROLLBACK *before* Gate 2 so
    # the user approves the action that actually runs — never silently swap a
    # post-approval action (that would break gate-everything and hand the user a more
    # destructive recovery than they authorized). Rollback restores a healthy .git AND
    # repairs a read-only rootfs in one move.
    # #3492 D3: on `live` a revert never runs (recovery.py says why). The proposal
    # becomes the ladder's next rung, RESTART_CONTAINER: it ends any process still
    # holding the update or checkout lock, and the server's systemd start runs the
    # boot repair where one is installed (#3492 D2). A restart does not fix a bad
    # candidate's code: that is the drop step, which #3492 C2 has the guardian run.
    # Checked after F.1, whose rollback also repairs the git a restart cannot.
    if diagnosis.recommended_action == RecoveryAction.REVERT_CODE:
        from dataclasses import replace

        from genesis.guardian.git_watch import container_git_supports_revert
        from genesis.guardian.recovery import container_on_live

        if not await container_git_supports_revert(config):
            logger.warning(
                "REVERT_CODE proposed but container git is unhealthy/read-only — "
                "redirecting the proposal to SNAPSHOT_ROLLBACK before approval"
            )
            diagnosis = replace(
                diagnosis,
                recommended_action=RecoveryAction.SNAPSHOT_ROLLBACK,
                likely_cause=(
                    diagnosis.likely_cause
                    + " — container git is unhealthy, so a code revert is unavailable; "
                    "proposing snapshot rollback instead"
                ),
            )
        elif await container_on_live(config.container_name):
            if config.recovery.live_engine:
                # The drop of the newest candidate, named before Gate 2 (#2978).
                diagnosis = await live_drop.live_revert_proposal(
                    config.container_name, diagnosis, sm.state.live_drop_attempt,
                )
            else:
                logger.warning("REVERT_CODE proposed on `live` — proposing RESTART_CONTAINER")
                diagnosis = replace(
                    diagnosis,
                    recommended_action=RecoveryAction.RESTART_CONTAINER,
                    likely_cause=(
                        diagnosis.likely_cause
                        + " — the checkout is on `live` (or could not be shown not to be), where "
                        "a code revert never runs. Proposing a container restart: it ends lock "
                        "holders and lets a boot repair run where one is installed. A bad "
                        "candidate is removed with `scripts/deploy_candidates drop <branch>`"
                    ),
                )

    # C2 (B2): the new proposal, after the live one is built; Gate 1 can wait for hours.
    diagnosis = await live_drop.hold_for_lock(config, diagnosis)
    logger.info(
        "Gate-1 approved; diagnosis: %s (confidence=%d%%, action=%s, source=%s)",
        diagnosis.likely_cause, diagnosis.confidence_pct,
        diagnosis.recommended_action.value, diagnosis.source,
    )

    # Persist the proposed diagnosis to the shared mount for Genesis to ingest.
    first_failure = sm.state.first_failure_at or datetime.now(UTC).isoformat()
    try:
        outage_s = (datetime.now(UTC) - datetime.fromisoformat(first_failure)).total_seconds()
    except (ValueError, TypeError):
        outage_s = 0.0
    write_diagnosis_result(diagnosis, config, outage_duration_s=outage_s)
    # A container restart or rollback while a drop may still run says so (#2978).
    diagnosis = await live_drop.interrupt_warning(
        config.container_name, diagnosis, _drop_attempt(config, sm),
    )
    diagnosis = _escalated_if_spent(sm, diagnosis)  # this proposal's own budget (#5007)

    if diagnosis.recommended_action == RecoveryAction.ESCALATE:
        if diagnosis.escalation in live_drop.WAITS:
            pass  # SF1: the escalation's wait alert is the one message (#4898 item 2)
        elif diagnosis.escalation == live_drop.HALF_DONE_DROP:  # (#2978)
            await telegram_channel.send_text(
                "Genesis is down and `live` still runs a candidate a drop removed from the "
                "manifest. `scripts/deploy_candidates rebuild` finishes the drop; then "
                "restart genesis-server."
            )
        else:
            # Investigation concluded there is no safe automated action — escalate
            # (the recovery engine sends a manual-intervention alert).
            await telegram_channel.send_text(
                "Investigation complete — no safe automated recovery available. "
                "Escalating for manual intervention."
            )
        # No Gate 2 follows this escalation: the between-gates continuation
        # (#5348) is spent here, before the escalation goes out.
        sm.clear_gate1_approved_pending()
        sm.persist()
        await recovery_engine.execute(diagnosis)
        return

    # ── Gate 2: authorize the specific action ─────────────────────────────
    gate2_text = _gate2_text(
        diagnosis, diagnosis.recommended_action == RecoveryAction.SNAPSHOT_ROLLBACK,
    )
    # Never Gate 1-like (#5348): Gate 2 is never re-used — a leftover prompt
    # is retired and this diagnosis's own Gate 2 goes out fresh, so the
    # approval always names the exact action that will run.
    gate2_msg_id = await _gate_to_wait(
        sm, telegram_channel, _GATE2_LABEL, gate2_text, reuse=False,
    )
    if gate2_msg_id is None:
        logger.error("Failed to send Gate 2 prompt — no recovery executed")
        await dispatcher.send(Alert(
            severity=AlertSeverity.CRITICAL,
            title="Genesis down — could not send action-approval prompt",
            body=(
                f"Proposed action: {diagnosis.recommended_action.value}. "
                "Guardian could not send the Telegram prompt. No recovery performed."
            ),
        ))
        # Failed delivery ≠ "already alerted" — let the next cycle retry.
        sm.clear_down_alert_sent()
        return

    kw2 = await _wait_for_gate_keyword(
        config, sm, dispatcher, telegram_channel, gate2_msg_id, _GATE2_LABEL,
        deadline_s=_GATE_WAIT_DEADLINE_S,
    )

    if kw2 == "__RECOVERED__":
        await telegram_channel.send_text(
            "✅ Genesis recovered on its own — standing down, no action taken"
        )
        snapshot = await collect_all_signals(config)
        sm.process(snapshot)
        sm.clear_down_alert_sent()
        return

    if kw2 == "DENY":
        await telegram_channel.send_text("Action rejected — no recovery performed.")
        sm.clear_down_alert_sent()
        return

    if kw2 != "APPROVE":
        # Defensive: never execute recovery on an unexpected gate reply. The
        # APPROVE check below is positive, not a fall-through.
        logger.error("Gate 2 unexpected reply %r — NOT executing recovery", kw2)
        sm.clear_down_alert_sent()
        return

    # kw2 == "APPROVE" → execute the approved action, unless it no longer stands.
    if not await _approval_stands(config, sm, telegram_channel, diagnosis.recommended_action.value):
        return
    logger.info(
        "Gate-2 approved — executing recovery action %s",
        diagnosis.recommended_action.value,
    )
    action = diagnosis.recommended_action.value
    last = _LastMoment(config)
    result = await recovery_engine.execute(diagnosis, still_stands=last)
    if await last.apply(result, sm, telegram_channel, action):
        return
    wait_s = sm.recovery_backoff_remaining_s(action)
    if getattr(result, "deferred", False) is True and wait_s <= _DEFERRED_WAIT_MAX_S:
        # Both gates approved, held by its own backoff (#5007): wait it out here,
        # then run it unless Genesis came back; no second diagnosis or prompt.
        await telegram_channel.send_text(
            f"Approved {action} did not run yet: {result.detail}. The Guardian waits it "
            "out, then runs it unless Genesis is back by then"
            + (" and if update.lock allows." if config.recovery.live_engine else ".")
        )
        if wait_s > 0:  # 0: it ran out between execute()'s read and this one
            await asyncio.sleep(wait_s + 1)
        # The tick's own stand-downs (run_check) and Genesis's pause, begun
        # during the wait, hold the approved action as they hold a new tick.
        if not await _approval_stands(config, sm, telegram_channel, action):
            return
        result = await recovery_engine.execute(diagnosis, still_stands=last)
        if await last.apply(result, sm, telegram_channel, action):
            return
    if getattr(result, "deferred", False) is True:  # both gates approved, nothing ran
        await telegram_channel.send_text(f"Approved {action} did not run: {result.detail}")
