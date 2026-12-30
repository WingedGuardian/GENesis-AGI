"""Self-healing remediation registry -- maps health probe results to corrective actions.

Design:
  - RemediationAction describes WHAT to do when a probe fails
  - RemediationRegistry evaluates probe results and runs matching actions
  - Governance levels control automation vs human involvement:
      L2 = auto-run (known safe, reversible)
      L3 = propose via outreach (needs user confirmation)
      L4 = alert only (informational)
  - Cooldown + max-attempts prevent runaway remediation loops
  - All command runs through asyncio.create_subprocess_exec (never os.kill)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import sys
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from genesis.observability.types import ProbeStatus
from genesis.security.output_scanner import scan_outbound
from genesis.util import tz
from genesis.util.systemd import systemctl_env
from genesis.util.tasks import tracked_task

logger = logging.getLogger(__name__)

# Outreach callback: async (severity: str, title: str, body: str). For a notice it
# returns False when the route held the notice back and it may be tried again later.
OutreachCallback = Callable[[str, str, str], Coroutine[Any, Any, bool | None]]

# Severities of the one-per-episode owner notice, as the outreach callback
# receives them. NOTICE_AFTER_START marks an episode first seen at server start.
NOTICE = "notice"
NOTICE_AFTER_START = "notice-after-start"

# A back-off never waits longer than a day between runs.
_MAX_BACKOFF_S = 86_400
# The listing bounds its own `du` at 7,200 s (scripts/disk_reclaim.py); this
# adds process start-up and only stops a report script that hangs outside it.
_REPORT_TIMEOUT_S = 7260
# The listing names directories relative to the home directory: an absolute
# home path in the notice is quarantined by the outbound content scan on the
# email and discord channels, so the notice would never arrive there.
_REPORT_HEADING = "Largest directories under the home directory (paths are relative to it):"
# The disk probe's DEGRADED threshold (probe_disk's warn_pct in
# observability/health.py). The listing measures the disk again after the
# cleanup; a reading below this means the cleanup relieved it after all.
_DISK_DEGRADED_PCT = 85.0
_REPORT_DISK = re.compile(r"^DISK: (\d+(?:\.\d+)?)% used")


@dataclass(frozen=True)
class RemediationAction:
    """A single remediation that can fire when a health probe fails."""

    name: str
    probe_name: str          # Which health probe triggers this
    condition: str           # Human-readable trigger condition
    command: list[str]       # What to run (e.g. ["systemctl", "restart", "qdrant"])
    governance_level: int    # L2=auto, L3=confirm, L4=alert-only
    reversible: bool = True
    cooldown_s: int = 300    # Min seconds between runs
    max_attempts: int = 3    # Max consecutive attempts before giving up
    timeout_s: int = 30      # Max seconds for the command (see _run_command)
    # When a run succeeds and the probe is still DEGRADED past the cooldown,
    # double the cooldown (up to a day) instead of re-running at the same rate.
    backoff_when_ineffective: bool = False
    # Run once per episode for the owner's notice; its REPORT:/UVCACHE: lines
    # go into the notice body.
    report_command: list[str] | None = None


@dataclass
class RemediationOutcome:
    """Result of evaluating/running a single remediation action."""

    action: RemediationAction
    triggered: bool          # Did the probe indicate failure?
    executed: bool           # Did we actually run the command?
    success: bool | None     # None if not run
    message: str
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


class RemediationRegistry:
    """Maps health probe results to remediation actions.

    Thread-safe via asyncio.Lock -- only one remediation runs at a time
    to prevent cascading restarts.
    """

    def __init__(self, *, outreach_fn: OutreachCallback | None = None) -> None:
        self._actions: list[RemediationAction] = []
        self._last_run: dict[str, float] = {}  # name -> monotonic timestamp
        self._consecutive_failures: dict[str, int] = {}  # name -> count
        # Per action with backoff_when_ineffective, in memory only. An episode
        # runs from the first non-HEALTHY evaluation to the next HEALTHY one
        # (or from server start), and a restart begins a new one.
        self._backoff: dict[str, int] = {}  # name -> current cooldown (s)
        self._ran_ok: set[str] = set()  # ran successfully this episode
        self._episode_start: dict[str, datetime] = {}
        self._notified: set[str] = set()  # this episode's notice is queued
        self._seen_healthy: set[str] = set()  # a HEALTHY evaluation since start
        self._notice_tasks: dict[str, asyncio.Task] = {}  # listing in flight
        self._closed = False  # aclose() ran: no new notice starts
        self._lock = asyncio.Lock()
        self._outreach_fn = outreach_fn
        self._escalation_callback = None

    def set_escalation_callback(self, fn) -> None:
        """Set callback for when remediation is exhausted.

        Callback signature: async (trigger_source, tier, reason, context) -> Any
        Used by the Sentinel to dispatch CC diagnosis when reflexes fail.
        """
        self._escalation_callback = fn

    @property
    def actions(self) -> list[RemediationAction]:
        """Read-only access to registered actions (for testing/inspection)."""
        return list(self._actions)

    def register(self, action: RemediationAction) -> None:
        """Register a remediation action. Idempotent by name."""
        if any(a.name == action.name for a in self._actions):
            logger.debug("Remediation %r already registered -- skipping", action.name)
            return
        self._actions.append(action)
        logger.info(
            "Registered remediation: %s (probe=%s, L%d)",
            action.name, action.probe_name, action.governance_level,
        )

    async def check_and_remediate(
        self,
        probe_results: dict[str, Any],
    ) -> list[RemediationOutcome]:
        """Check probe results against all registered actions and remediate.

        Args:
            probe_results: dict mapping probe name to ProbeResult (or dict
                with at least a "status" key).

        Returns:
            List of outcomes for every action whose probe was present.
        """
        outcomes: list[RemediationOutcome] = []
        async with self._lock:
            for action in self._actions:
                probe = probe_results.get(action.probe_name)
                if probe is None:
                    continue
                outcome = await self._evaluate(action, probe)
                outcomes.append(outcome)
        return outcomes

    def reset_failures(self, name: str) -> None:
        """Reset consecutive failure count for a named remediation."""
        self._consecutive_failures.pop(name, None)

    async def _evaluate(
        self,
        action: RemediationAction,
        probe: Any,
    ) -> RemediationOutcome:
        """Evaluate a single action against its probe result."""
        # Determine probe status
        status = _extract_status(probe)
        if status == ProbeStatus.HEALTHY:
            # Probe healthy -- reset failure counter
            self._consecutive_failures.pop(action.name, None)
            if action.backoff_when_ineffective:
                # The episode is over: the next one starts at the base cooldown
                # and may notify. _last_run stays, so a probe that hovers at
                # its threshold cannot run the action more often than that.
                self._backoff.pop(action.name, None)
                self._ran_ok.discard(action.name)
                self._notified.discard(action.name)
                self._episode_start.pop(action.name, None)
                self._seen_healthy.add(action.name)
            return RemediationOutcome(
                action=action,
                triggered=False,
                executed=False,
                success=None,
                message="Probe healthy",
            )

        # Probe indicates failure -- action is triggered
        # Check max attempts
        failures = self._consecutive_failures.get(action.name, 0)
        if failures >= action.max_attempts:
            msg = (
                f"Max attempts ({action.max_attempts}) reached for "
                f"{action.name} -- manual intervention needed"
            )
            logger.error(msg)
            if self._outreach_fn:
                try:
                    await self._outreach_fn(
                        "critical",
                        f"Remediation exhausted: {action.name}",
                        msg,
                    )
                except Exception:
                    logger.error(
                        "Failed to send outreach for exhausted remediation",
                        exc_info=True,
                    )
            if self._escalation_callback:
                try:
                    await self._escalation_callback(
                        trigger_source="remediation_exhausted",
                        tier=3,
                        reason=msg,
                        context={"action_name": action.name, "probe_name": action.probe_name},
                    )
                except Exception:
                    logger.error(
                        "Failed to escalate exhausted remediation to Sentinel",
                        exc_info=True,
                    )
            return RemediationOutcome(
                action=action,
                triggered=True,
                executed=False,
                success=None,
                message=msg,
            )

        # Check cooldown. A grown back-off applies only while the probe is short
        # of DOWN and the last run succeeded; DOWN and a failed run keep the
        # base cooldown, so the failure count and the exhausted branch above
        # keep their timing.
        backing_off = (
            action.backoff_when_ineffective
            and status != ProbeStatus.DOWN
            and failures == 0
        )
        cooldown_s = (
            self._backoff.get(action.name, action.cooldown_s)
            if backing_off else action.cooldown_s
        )
        if action.backoff_when_ineffective:
            episode_start = self._episode_start.setdefault(action.name, datetime.now(UTC))
        last_run_at = self._last_run.get(action.name)
        if last_run_at is not None:
            elapsed = time.monotonic() - last_run_at
            if elapsed < cooldown_s:
                return RemediationOutcome(
                    action=action,
                    triggered=True,
                    executed=False,
                    success=None,
                    message=f"In cooldown -- {cooldown_s - elapsed:.0f}s remaining",
                )

        # Past the cooldown, a run that succeeded earlier in this episode has
        # not relieved the probe: wait twice as long before the run after this
        # one. The first evaluation of an episode never gets here.
        ineffective = (
            backing_off
            and status == ProbeStatus.DEGRADED
            and action.name in self._ran_ok
        )
        if ineffective:
            self._backoff[action.name] = min(cooldown_s * 2, _MAX_BACKOFF_S)
            logger.info(
                "Remediation %s ran and %s is still %s; cooldown is now %ds",
                action.name, action.probe_name, status, self._backoff[action.name],
            )

        # Governance routing
        if action.governance_level >= 4:
            # L4: alert only
            msg = (
                f"Alert: {action.name} triggered "
                f"(probe {action.probe_name} is {status})"
            )
            logger.warning(msg)
            if self._outreach_fn:
                try:
                    await self._outreach_fn(
                        "warning",
                        f"Health alert: {action.name}",
                        msg,
                    )
                except Exception:
                    logger.error("Failed to send alert outreach", exc_info=True)
            self._last_run[action.name] = time.monotonic()
            return RemediationOutcome(
                action=action,
                triggered=True,
                executed=False,
                success=None,
                message=msg,
            )

        if action.governance_level == 3:
            # L3: propose via outreach, don't auto-run
            msg = f"Proposing remediation: {action.name} -- {action.condition}"
            logger.info(msg)
            if self._outreach_fn:
                try:
                    await self._outreach_fn(
                        "error",
                        f"Remediation proposed: {action.name}",
                        f"{action.condition}\nCommand: {' '.join(action.command)}",
                    )
                except Exception:
                    logger.error("Failed to send proposal outreach", exc_info=True)
            self._last_run[action.name] = time.monotonic()
            return RemediationOutcome(
                action=action,
                triggered=True,
                executed=False,
                success=None,
                message=msg,
            )

        # L2: auto-run
        logger.info(
            "Running remediation: %s -- %s",
            action.name, " ".join(action.command),
        )
        success = await self._run_command(action)
        self._last_run[action.name] = time.monotonic()
        if ineffective:
            self._start_notice(action, probe, episode_start)
        if success:
            self._consecutive_failures.pop(action.name, None)
            if action.backoff_when_ineffective:
                self._ran_ok.add(action.name)
            return RemediationOutcome(
                action=action,
                triggered=True,
                executed=True,
                success=True,
                message=f"Remediation {action.name} succeeded",
            )
        else:
            self._consecutive_failures[action.name] = failures + 1
            return RemediationOutcome(
                action=action,
                triggered=True,
                executed=True,
                success=False,
                message=(
                    f"Remediation {action.name} failed "
                    f"(attempt {failures + 1}/{action.max_attempts})"
                ),
            )

    async def aclose(self) -> None:
        """Cancel any notice still in flight and wait for it.

        The awareness loop calls this on stop, before the runtime closes the
        database a finishing notice would write to.
        """
        # Shutdown cancels a running tick, but a step that swallowed the cancel
        # could still reach _start_notice after this snapshot: none starts then.
        self._closed = True
        tasks = list(self._notice_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _start_notice(
        self, action: RemediationAction, probe: Any, episode_start: datetime,
    ) -> None:
        """Start this episode's one owner notice, unless it is sent or under way."""
        if self._closed or action.name in self._notified or action.name in self._notice_tasks:
            return
        if self._outreach_fn is None:
            logger.warning(
                "Remediation %s is not relieving %s and no notice can be sent: "
                "no outreach route is configured",
                action.name, action.probe_name,
            )
            self._notified.add(action.name)
            return
        # Off the awareness tick: the listing walks HOME and can take minutes.
        self._notice_tasks[action.name] = tracked_task(
            self._send_notice(action, _pct_used(probe), episode_start),
            name=f"remediation-notice-{action.name}",
            logger=logger,
        )

    async def _send_notice(
        self, action: RemediationAction, pct_used: Any, episode_start: datetime,
    ) -> None:
        try:
            lines: list[str] = []
            if action.report_command:
                ok, out = await self._exec(
                    f"{action.name} report", action.report_command, _REPORT_TIMEOUT_S,
                )
                output = out.decode(errors="replace").splitlines() if ok else []
                # The probe reading was taken before this episode's latest
                # cleanup; the listing measured the disk after it.
                fresh = next(
                    (float(m[1]) for ln in output if (m := _REPORT_DISK.match(ln))), None,
                )
                if fresh is not None:
                    if fresh < _DISK_DEGRADED_PCT:
                        logger.info(
                            "Remediation %s notice dropped: the disk is at %.1f%% after cleanup",
                            action.name, fresh,
                        )
                        return
                    pct_used = fresh
                listed = [ln for ln in output if ln.startswith(("REPORT:", "UVCACHE:"))]
                # A line the outbound content scan flags (a directory named for
                # an IP address, say) would get the whole notice quarantined on
                # email. The channel is not known here, so leave out that line,
                # not the notice, whatever the channel.
                kept = [ln for ln in listed if scan_outbound(ln).safe]
                lines = [
                    _REPORT_HEADING,
                    *(kept or ([] if listed else ["size listing unavailable", "UVCACHE: unknown"])),
                ]
                if len(kept) < len(listed):
                    lines.append(
                        f"{len(listed) - len(kept)} line(s) left out: the outbound content "
                        "scan on email would stop the notice with them in it."
                    )
            if self._episode_start.get(action.name) is not episode_start:
                # The probe went HEALTHY while the listing ran; "still above"
                # would no longer be true.
                logger.info(
                    "Remediation %s notice dropped: its episode ended during the listing",
                    action.name,
                )
                return
            since = tz.fmt_short(episode_start.isoformat())
            body = "\n".join([
                f"Since {since}, disk is at {pct_used}%. "
                f"Automatic cleanup ran and it is still above {_DISK_DEGRADED_PCT:g}%.",
                *lines,
            ])
            # A restart forgets the episode, so one that began at server start
            # may repeat a notice already sent; the route decides (it can see
            # the queue). The title is the notice's key: one per episode.
            severity = NOTICE if action.name in self._seen_healthy else NOTICE_AFTER_START
            queued = await self._outreach_fn(
                severity, f"{action.name}:{episode_start.isoformat()}", body,
            )
            # False: the route held the notice back (one went out shortly
            # before a restart). The episode stays eligible, so a later run in
            # it can notify once the hold has passed.
            if queued is not False and self._episode_start.get(action.name) is episode_start:
                self._notified.add(action.name)
        finally:
            self._notice_tasks.pop(action.name, None)

    async def _run_command(self, action: RemediationAction) -> bool:
        """Run a remediation command. Returns True on success."""
        if not action.command:
            logger.error("Remediation %s has empty command -- skipping", action.name)
            return False
        return (await self._exec(action.name, action.command, action.timeout_s))[0]

    async def _exec(self, name: str, command: list[str], timeout_s: int) -> tuple[bool, bytes]:
        """Run one command. Returns (succeeded, its stdout)."""
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=systemctl_env(),
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_s,
            )
            if proc.returncode == 0:
                logger.info("Remediation %s completed (rc=0)", name)
                return True, stdout
            logger.error(
                "Remediation %s failed (rc=%d): %s",
                name,
                proc.returncode,
                stderr.decode(errors="replace").strip()[:500],
            )
            return False, stdout
        except asyncio.CancelledError:
            # Shutdown cancelled a listing still walking HOME (aclose): stop the
            # child too, so it does not outlive the runtime that started it.
            if proc is not None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
            raise
        except TimeoutError:
            # Kill the hung child AND reap it so it can't leak a zombie / an
            # unclosed subprocess transport after we give up.
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
            logger.error(
                "Remediation %s timed out after %ds",
                name, timeout_s, exc_info=True,
            )
            return False, b""
        except FileNotFoundError:
            logger.error(
                "Remediation %s command not found: %s",
                name,
                command[0],
                exc_info=True,
            )
            return False, b""
        except Exception:
            logger.error(
                "Remediation %s failed unexpectedly", name, exc_info=True,
            )
            return False, b""


def _pct_used(probe: Any) -> Any:
    """The disk probe's percent used, or "?" for a probe that carries none."""
    details = probe.get("details") if isinstance(probe, dict) else getattr(probe, "details", None)
    return (details or {}).get("pct_used", "?")


def _extract_status(probe: Any) -> ProbeStatus:
    """Extract ProbeStatus from a ProbeResult or dict.

    Unknown/malformed inputs return DOWN (fail-safe) — a probe that
    cannot be evaluated should not suppress remediation.
    """
    if hasattr(probe, "status"):
        status = probe.status
    elif isinstance(probe, dict):
        status = probe.get("status", ProbeStatus.DOWN)
    else:
        return ProbeStatus.DOWN

    if isinstance(status, ProbeStatus):
        return status
    try:
        return ProbeStatus(str(status))
    except ValueError:
        return ProbeStatus.DOWN


# ---------------------------------------------------------------------------
# Default remediation actions
# ---------------------------------------------------------------------------


def _disk_reclaim_command() -> list[str]:
    """Build the reactive disk-reclaim command (absolute, venv-python).

    Runs from the genesis-server context (has passwordless sudo), so --system
    also clears /var (apt/journald). ``--if-above 90`` gates the MEDIUM tier,
    which holds no targets today; the CHEAP tier (regenerable package caches)
    always clears.
    ``--fail-above 90`` makes the script exit non-zero if the disk is still
    critical afterwards, so the registry escalates via max_attempts.
    ``--last-resort-above 101`` keeps the code-intel index DBs out of this
    path at every disk level: deleting them forces full re-index storms, and
    that call belongs only to the disk guardian's RED pass (#2567). Passed
    explicitly rather than relying on the script's default.
    """
    from genesis.env import repo_root

    script = repo_root() / "scripts" / "disk_reclaim.py"
    return [
        sys.executable, str(script),
        "--apply", "--if-above", "90", "--fail-above", "90",
        "--last-resort-above", "101", "--system",
    ]


def _disk_report_command() -> list[str]:
    """The same script's read-only listing of what holds the disk."""
    from genesis.env import repo_root

    return [sys.executable, str(repo_root() / "scripts" / "disk_reclaim.py"), "--report-largest"]


DEFAULT_REMEDIATIONS: list[RemediationAction] = [
    RemediationAction(
        name="qdrant_restart",
        probe_name="qdrant",
        condition="Qdrant health probe returns DOWN",
        # Qdrant is a systemd USER unit (~/.config/systemd/user/qdrant.service);
        # without --user this targets the system manager and fails with
        # "Access denied" (rc=4), leaving qdrant self-heal non-functional.
        # Mirrors awareness_restart below.
        command=["systemctl", "--user", "restart", "qdrant"],
        governance_level=2,
        reversible=True,
        cooldown_s=300,
        max_attempts=3,
    ),
    # The RESTART response to a stale scheduler heartbeat lives in the
    # external watchdog (autonomy/watchdog.py zombie-scheduler path), which
    # runs out-of-process every ~5 min with heavy-workload / boot-stabilization
    # / deploy-window / backoff guards. In-loop we only ALERT: an action
    # evaluated inside the awareness tick cannot restart a hung awareness
    # loop anyway (its predecessor, awareness_restart, was doubly dead — its
    # probe was never registered, and it restarted genesis-bridge, a stale
    # mapping from when the awareness loop lived in the bridge; starting the
    # bridge alongside the server causes a getUpdates dual-poller conflict).
    RemediationAction(
        name="scheduler_heartbeat_alert",
        probe_name="scheduler_heartbeats",
        condition="A scheduler heartbeat (awareness/surplus) stale >15min",
        command=[],  # Alert-only, no command
        governance_level=4,
        reversible=True,
        cooldown_s=3600,
        max_attempts=1,
    ),
    RemediationAction(
        name="ollama_alert",
        probe_name="ollama",
        condition="Ollama service unreachable",
        command=[],  # Alert-only, no command
        governance_level=4,
        reversible=True,
        cooldown_s=86400,
        max_attempts=1,
    ),
    RemediationAction(
        name="disk_cleanup",
        probe_name="disk",
        condition=(
            "Disk DEGRADED (>=85%): clear regenerable package caches + /var. "
            "Never clears the code-intel indexes (the disk guardian's RED "
            "pass does that). Escalates if still >=90% after cleanup."
        ),
        # L2 auto-run: deletes ONLY regenerable package caches + journald/apt
        # vacuum. The code-intel index DBs are pinned out (#2567).
        command=_disk_reclaim_command(),
        governance_level=2,
        reversible=True,
        # Short cooldown + low attempts so a genuinely-stuck disk (caches can't
        # relieve it) escalates to a critical alert in ~30-60min, not ~18h —
        # well before it can climb to 100%. Re-runs are cheap (caches already
        # cleared → fast no-op).
        cooldown_s=1800,    # 30min
        max_attempts=2,
        timeout_s=300,      # multi-GB rmtree legitimately exceeds the 30s default
        # At 85-90% a run that succeeds frees nothing more, and nothing above
        # escalates (that needs >=90%), so it used to re-run every 30 minutes
        # for nothing (#6030). The cooldown now doubles per such run and the
        # owner gets one alert per episode listing what holds the space.
        backoff_when_ineffective=True,
        report_command=_disk_report_command(),
    ),
    RemediationAction(
        name="stale_browser_alert",
        probe_name="browser_processes",
        condition="4+ browser-related processes detected (may be orphaned)",
        command=[],  # Alert-only — no command. Process reaper handles actual
        # killing with age-aware 4h threshold. L2 auto-kill is unsafe because
        # a single Camoufox session spawns 7-9 child processes (parent +
        # content procs), immediately exceeding the DOWN threshold.
        governance_level=4,
        reversible=True,
        cooldown_s=3600,
        max_attempts=1,
    ),
]


def register_defaults(registry: RemediationRegistry) -> None:
    """Register all default remediation actions."""
    from genesis.env import ollama_enabled

    for action in DEFAULT_REMEDIATIONS:
        if action.name == "ollama_alert" and not ollama_enabled():
            continue
        registry.register(action)
