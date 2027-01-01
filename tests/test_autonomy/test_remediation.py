"""Tests for genesis.autonomy.remediation -- self-healing registry."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.autonomy.remediation import (
    DEFAULT_REMEDIATIONS,
    RemediationAction,
    RemediationRegistry,
    register_defaults,
)
from genesis.observability.types import ProbeResult, ProbeStatus
from genesis.security.output_scanner import scan_outbound

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _healthy_probe(name: str = "qdrant") -> ProbeResult:
    return ProbeResult(
        name=name,
        status=ProbeStatus.HEALTHY,
        latency_ms=1.0,
        checked_at="2026-03-18T00:00:00+00:00",
    )


def _down_probe(name: str = "qdrant") -> ProbeResult:
    return ProbeResult(
        name=name,
        status=ProbeStatus.DOWN,
        latency_ms=1.0,
        message="Connection refused",
        checked_at="2026-03-18T00:00:00+00:00",
    )


def _l2_action(name: str = "test_restart", probe: str = "qdrant") -> RemediationAction:
    return RemediationAction(
        name=name,
        probe_name=probe,
        condition="Test condition",
        command=["echo", "restarting"],
        governance_level=2,
        reversible=True,
        cooldown_s=10,
        max_attempts=3,
    )


def _l3_action() -> RemediationAction:
    return RemediationAction(
        name="disk_cleanup",
        probe_name="disk",
        condition="Disk usage high",
        command=["sudo", "journalctl", "--vacuum-size=100M"],
        governance_level=3,
        cooldown_s=60,
        max_attempts=2,
    )


def _l4_action() -> RemediationAction:
    return RemediationAction(
        name="ollama_alert",
        probe_name="ollama",
        condition="Ollama unreachable",
        command=[],
        governance_level=4,
        cooldown_s=60,
        max_attempts=1,
    )


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

class TestDefaultCommandScoping:
    """Guardrail: systemctl unit restarts must target the user manager.

    Genesis services (qdrant, genesis-bridge) are systemd USER units; a bare
    `systemctl restart X` hits the system manager and fails rc=4 Access denied,
    silently disabling self-heal. Regression pin so a new action can't drop
    --user. (Non-systemctl commands like the disk_reclaim python script, which
    legitimately uses a --system flag of its own, are out of scope.)
    """

    def test_qdrant_restart_uses_user_manager(self):
        qdrant = [a for a in DEFAULT_REMEDIATIONS if a.name == "qdrant_restart"][0]
        assert qdrant.command == ["systemctl", "--user", "restart", "qdrant"]

    def test_all_systemctl_restarts_are_user_scoped(self):
        for action in DEFAULT_REMEDIATIONS:
            cmd = action.command
            if cmd and cmd[0] == "systemctl":
                assert "--user" in cmd, (
                    f"{action.name}: systemctl command {cmd} missing --user — "
                    f"will fail against the system manager (Access denied)"
                )


class TestRegistration:
    def test_register_action(self):
        reg = RemediationRegistry()
        action = _l2_action()
        reg.register(action)
        assert len(reg.actions) == 1
        assert reg.actions[0].name == "test_restart"

    def test_idempotent_registration(self):
        reg = RemediationRegistry()
        action = _l2_action()
        reg.register(action)
        reg.register(action)
        assert len(reg.actions) == 1

    def test_register_defaults(self):
        reg = RemediationRegistry()
        with patch("genesis.env.ollama_enabled", return_value=True):
            register_defaults(reg)
        assert len(reg.actions) == len(DEFAULT_REMEDIATIONS)
        names = {a.name for a in reg.actions}
        assert "qdrant_restart" in names
        assert "scheduler_heartbeat_alert" in names
        assert "ollama_alert" in names
        assert "disk_cleanup" in names
        # The dead awareness_restart (unregistered probe; restarted the
        # legacy bridge → dual-poller) must never come back.
        assert "awareness_restart" not in names

    def test_scheduler_heartbeat_alert_is_alert_only(self):
        alert = [
            a for a in DEFAULT_REMEDIATIONS
            if a.name == "scheduler_heartbeat_alert"
        ][0]
        assert alert.governance_level == 4   # alert-only — restart is the
        assert alert.command == []           # external watchdog's job
        assert alert.probe_name == "scheduler_heartbeats"

    def test_no_action_targets_genesis_bridge(self):
        """Remediation must never (re)start the legacy bridge alongside the
        server — that is the dual-getUpdates incident class."""
        for action in DEFAULT_REMEDIATIONS:
            assert "genesis-bridge.service" not in action.command, action.name

    def test_default_timeout_s(self):
        # New per-action timeout defaults to 30s (no behavior change for others).
        assert _l2_action().timeout_s == 30

    def test_disk_cleanup_is_autorun_reclaim(self):
        disk = [a for a in DEFAULT_REMEDIATIONS if a.name == "disk_cleanup"][0]
        assert disk.governance_level == 2          # auto-run (regenerable only)
        assert disk.timeout_s == 300               # multi-GB rmtree needs > 30s
        assert any("disk_reclaim.py" in part for part in disk.command)
        assert "--if-above" in disk.command and "--fail-above" in disk.command

    def test_disk_cleanup_never_clears_index_dbs(self):
        # #2567: index deletion belongs only to the disk guardian's RED pass.
        disk = [a for a in DEFAULT_REMEDIATIONS if a.name == "disk_cleanup"][0]
        flag = disk.command.index("--last-resort-above")
        assert float(disk.command[flag + 1]) > 100


# ---------------------------------------------------------------------------
# L2: Auto-run
# ---------------------------------------------------------------------------

class TestL2AutoRun:
    @pytest.mark.asyncio
    async def test_healthy_probe_no_action(self):
        reg = RemediationRegistry()
        reg.register(_l2_action())
        outcomes = await reg.check_and_remediate({"qdrant": _healthy_probe()})
        assert len(outcomes) == 1
        assert not outcomes[0].triggered
        assert not outcomes[0].executed

    @pytest.mark.asyncio
    async def test_down_probe_triggers_remediation(self):
        reg = RemediationRegistry()
        reg.register(_l2_action())
        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        mock_proc.communicate = AsyncMock(return_value=(b"ok", b""))
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            outcomes = await reg.check_and_remediate({"qdrant": _down_probe()})
        assert len(outcomes) == 1
        o = outcomes[0]
        assert o.triggered
        assert o.executed
        assert o.success is True

    @pytest.mark.asyncio
    async def test_failed_command_increments_failures(self):
        reg = RemediationRegistry()
        reg.register(_l2_action())
        mock_proc = AsyncMock()
        mock_proc.returncode = 1
        mock_proc.communicate = AsyncMock(return_value=(b"", b"error"))
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            outcomes = await reg.check_and_remediate({"qdrant": _down_probe()})
        assert outcomes[0].success is False
        assert "attempt 1/3" in outcomes[0].message

    @pytest.mark.asyncio
    async def test_max_attempts_blocks_further_runs(self):
        reg = RemediationRegistry()
        reg.register(_l2_action(name="maxed", probe="qdrant"))
        # Simulate reaching max
        reg._consecutive_failures["maxed"] = 3
        outcomes = await reg.check_and_remediate({"qdrant": _down_probe()})
        assert outcomes[0].triggered
        assert not outcomes[0].executed
        assert "Max attempts" in outcomes[0].message

    @pytest.mark.asyncio
    async def test_cooldown_prevents_rerun(self):
        reg = RemediationRegistry()
        action = _l2_action()
        reg.register(action)
        # Simulate recent run
        reg._last_run[action.name] = time.monotonic()
        outcomes = await reg.check_and_remediate({"qdrant": _down_probe()})
        assert outcomes[0].triggered
        assert not outcomes[0].executed
        assert "cooldown" in outcomes[0].message.lower()

    @pytest.mark.asyncio
    async def test_expired_cooldown_allows_rerun(self):
        reg = RemediationRegistry()
        action = _l2_action()
        reg.register(action)
        # Simulate old run (well past cooldown)
        reg._last_run[action.name] = time.monotonic() - 9999
        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        mock_proc.communicate = AsyncMock(return_value=(b"ok", b""))
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            outcomes = await reg.check_and_remediate({"qdrant": _down_probe()})
        assert outcomes[0].executed
        assert outcomes[0].success is True

    @pytest.mark.asyncio
    async def test_healthy_resets_failure_counter(self):
        reg = RemediationRegistry()
        action = _l2_action()
        reg.register(action)
        reg._consecutive_failures[action.name] = 2
        await reg.check_and_remediate({"qdrant": _healthy_probe()})
        assert action.name not in reg._consecutive_failures

    @pytest.mark.asyncio
    async def test_missing_probe_skipped(self):
        reg = RemediationRegistry()
        reg.register(_l2_action())
        outcomes = await reg.check_and_remediate({"other_probe": _down_probe("other")})
        assert len(outcomes) == 0


# ---------------------------------------------------------------------------
# L3: Propose
# ---------------------------------------------------------------------------

class TestL3Propose:
    @pytest.mark.asyncio
    async def test_l3_proposes_via_outreach(self):
        outreach = AsyncMock()
        reg = RemediationRegistry(outreach_fn=outreach)
        reg.register(_l3_action())
        outcomes = await reg.check_and_remediate({
            "disk": _down_probe("disk"),
        })
        assert len(outcomes) == 1
        assert outcomes[0].triggered
        assert not outcomes[0].executed
        assert "Proposing" in outcomes[0].message
        outreach.assert_called_once()
        call_args = outreach.call_args[0]
        assert call_args[0] == "error"  # severity

    @pytest.mark.asyncio
    async def test_l3_without_outreach_fn(self):
        reg = RemediationRegistry()  # No outreach_fn
        reg.register(_l3_action())
        outcomes = await reg.check_and_remediate({
            "disk": _down_probe("disk"),
        })
        assert outcomes[0].triggered
        assert not outcomes[0].executed


# ---------------------------------------------------------------------------
# L4: Alert only
# ---------------------------------------------------------------------------

class TestL4Alert:
    @pytest.mark.asyncio
    async def test_l4_alerts_via_outreach(self):
        outreach = AsyncMock()
        reg = RemediationRegistry(outreach_fn=outreach)
        reg.register(_l4_action())
        outcomes = await reg.check_and_remediate({
            "ollama": _down_probe("ollama"),
        })
        assert len(outcomes) == 1
        assert outcomes[0].triggered
        assert not outcomes[0].executed
        assert "Alert" in outcomes[0].message
        outreach.assert_called_once()
        call_args = outreach.call_args[0]
        assert call_args[0] == "warning"

    @pytest.mark.asyncio
    async def test_l4_without_outreach_fn(self):
        reg = RemediationRegistry()
        reg.register(_l4_action())
        outcomes = await reg.check_and_remediate({
            "ollama": _down_probe("ollama"),
        })
        assert outcomes[0].triggered
        assert not outcomes[0].executed


# ---------------------------------------------------------------------------
# Command failure modes
# ---------------------------------------------------------------------------

class TestCommandFailures:
    @pytest.mark.asyncio
    async def test_command_timeout(self):
        reg = RemediationRegistry()
        reg.register(_l2_action())
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(side_effect=TimeoutError)
        mock_proc.kill = MagicMock()  # real asyncio Process.kill() is synchronous
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            outcomes = await reg.check_and_remediate({"qdrant": _down_probe()})
        assert outcomes[0].executed
        assert outcomes[0].success is False
        mock_proc.kill.assert_called_once()  # hung child is killed on timeout

    @pytest.mark.asyncio
    async def test_command_not_found(self):
        reg = RemediationRegistry()
        reg.register(_l2_action())
        with patch(
            "asyncio.create_subprocess_exec",
            side_effect=FileNotFoundError("echo"),
        ):
            outcomes = await reg.check_and_remediate({"qdrant": _down_probe()})
        assert outcomes[0].executed
        assert outcomes[0].success is False

    @pytest.mark.asyncio
    async def test_empty_command_skipped(self):
        reg = RemediationRegistry()
        action = RemediationAction(
            name="empty",
            probe_name="test",
            condition="test",
            command=[],
            governance_level=2,
        )
        reg.register(action)
        outcomes = await reg.check_and_remediate({
            "test": _down_probe("test"),
        })
        assert outcomes[0].executed
        assert outcomes[0].success is False

    @pytest.mark.asyncio
    async def test_max_attempts_sends_outreach(self):
        outreach = AsyncMock()
        reg = RemediationRegistry(outreach_fn=outreach)
        action = _l2_action()
        reg.register(action)
        reg._consecutive_failures[action.name] = 3
        await reg.check_and_remediate({"qdrant": _down_probe()})
        outreach.assert_called_once()
        assert "exhausted" in outreach.call_args[0][1].lower()


# ---------------------------------------------------------------------------
# Dict-based probe results
# ---------------------------------------------------------------------------

class TestDictProbes:
    @pytest.mark.asyncio
    async def test_dict_probe_down(self):
        reg = RemediationRegistry()
        reg.register(_l2_action())
        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        mock_proc.communicate = AsyncMock(return_value=(b"ok", b""))
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            outcomes = await reg.check_and_remediate({
                "qdrant": {"status": "down"},
            })
        assert outcomes[0].triggered
        assert outcomes[0].executed

    @pytest.mark.asyncio
    async def test_dict_probe_healthy(self):
        reg = RemediationRegistry()
        reg.register(_l2_action())
        outcomes = await reg.check_and_remediate({
            "qdrant": {"status": "healthy"},
        })
        assert not outcomes[0].triggered


# ---------------------------------------------------------------------------
# Reset
# ---------------------------------------------------------------------------

class TestReset:
    def test_reset_failures(self):
        reg = RemediationRegistry()
        reg._consecutive_failures["foo"] = 5
        reg.reset_failures("foo")
        assert "foo" not in reg._consecutive_failures

    def test_reset_nonexistent(self):
        reg = RemediationRegistry()
        reg.reset_failures("nonexistent")  # Should not raise


# ---------------------------------------------------------------------------
# Back-off when a run succeeds and the probe stays DEGRADED (#6030)
# ---------------------------------------------------------------------------

_LISTING = (
    b"DISK: 87.3% used; 10.00 GB of 20.00 GB used is under the home directory\n"
    b"REPORT: 6.00 GB a/big\n"
    b"REPORT: 2.00 GB b/mid\n"
    b"UVCACHE: 40.0 MB .cache/uv\n"
)


def _flagged(**overrides) -> RemediationAction:
    fields = {
        "name": "cleanup",
        "probe_name": "disk",
        "condition": "Disk above the warning level",
        "command": ["cleanup"],
        "governance_level": 2,
        "cooldown_s": 1800,
        "max_attempts": 2,
        "backoff_when_ineffective": True,
        "report_command": ["report"],
    }
    return RemediationAction(**{**fields, **overrides})


def _disk(status: ProbeStatus, pct: float = 87.3) -> ProbeResult:
    return ProbeResult(name="disk", status=status, latency_ms=1.0, details={"pct_used": pct})


class _Runner:
    """Stands in for the subprocess layer: one process per command.

    ``hold`` keeps the listing running until the test releases it, so a test
    can look at the registry while a notice task is in flight.
    """

    def __init__(self, *, cleanup_rc: int = 0, report_rc: int = 0, report_out: bytes = _LISTING):
        self.cleanup_rc = cleanup_rc
        self.report_rc = report_rc
        self.report_out = report_out
        self.hold: asyncio.Event | None = None
        self.commands: list[str] = []
        self.procs: list[AsyncMock] = []

    async def __call__(self, *command, **_kwargs):
        self.commands.append(command[0])
        proc = AsyncMock()
        proc.kill = MagicMock()
        self.procs.append(proc)
        if command[0] == "report":
            proc.returncode = self.report_rc

            async def communicate():
                if self.hold is not None:
                    await self.hold.wait()
                return self.report_out, b""

            proc.communicate = communicate
        else:
            proc.returncode = self.cleanup_rc
            proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc


async def _tick(reg, status, runner, *, elapsed: float | None = None, settle: bool = True):
    """One evaluation. ``elapsed`` ages the last run first; ``settle`` awaits
    the notice task the evaluation may have started."""
    if elapsed is not None:
        reg._last_run["cleanup"] = time.monotonic() - elapsed
    with patch("asyncio.create_subprocess_exec", runner):
        (outcome,) = await reg.check_and_remediate({"disk": _disk(status)})
        if settle:
            for task in list(reg._notice_tasks.values()):
                await asyncio.gather(task, return_exceptions=True)
        else:
            # Let a task that was just started reach its (held) listing while
            # the subprocess layer is still the stand-in.
            await asyncio.sleep(0.01)
    return outcome


def _registry(outreach=None, **overrides) -> RemediationRegistry:
    reg = RemediationRegistry(outreach_fn=outreach)
    reg.register(_flagged(**overrides))
    return reg


class TestBackoffWhenIneffective:
    @pytest.mark.asyncio
    async def test_first_evaluation_of_an_episode_runs_and_is_never_ineffective(self):
        outreach = AsyncMock()
        reg, runner = _registry(outreach), _Runner()
        outcome = await _tick(reg, ProbeStatus.DEGRADED, runner)
        assert outcome.executed and outcome.success
        assert "cleanup" not in reg._backoff
        assert runner.commands == ["cleanup"]
        outreach.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_run_that_changes_nothing_doubles_the_cooldown_each_time(self):
        reg, runner = _registry(AsyncMock()), _Runner()
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        # Inside the base cooldown nothing runs and nothing doubles.
        held = await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1799)
        assert not held.executed and "cleanup" not in reg._backoff
        ran = await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        assert ran.executed and reg._backoff["cleanup"] == 3600
        # The doubled value is now the cooldown, and the message reports it.
        held = await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        assert not held.executed
        assert "cooldown" in held.message.lower() and "1799s remaining" in held.message
        ran = await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=3601)
        assert ran.executed and reg._backoff["cleanup"] == 7200

    @pytest.mark.asyncio
    async def test_the_cooldown_stops_growing_at_a_day(self):
        reg, runner = _registry(AsyncMock()), _Runner()
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        reg._backoff["cleanup"] = 50_000
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=50_001)
        assert reg._backoff["cleanup"] == 86_400
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=86_401)
        assert reg._backoff["cleanup"] == 86_400

    @pytest.mark.asyncio
    async def test_healthy_ends_the_episode_and_the_next_one_starts_clean(self):
        outreach = AsyncMock()
        reg, runner = _registry(outreach), _Runner()
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        assert reg._backoff and reg._ran_ok and reg._notified and reg._episode_start
        await _tick(reg, ProbeStatus.HEALTHY, runner)
        for state in (reg._backoff, reg._ran_ok, reg._notified, reg._episode_start):
            assert "cleanup" not in state
        # The last run is remembered, so a disk hovering at its threshold cannot
        # run the action more often than the base cooldown allows.
        before = outreach.call_count
        assert "cleanup" in reg._last_run
        # No `elapsed` here: it would rewrite the very entry under test.
        held = await _tick(reg, ProbeStatus.DEGRADED, runner)
        assert not held.executed and "cooldown" in held.message.lower()
        # Past it, the new episode's first run doubles nothing and notifies nobody.
        outcome = await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        assert outcome.executed and "cleanup" not in reg._backoff
        assert outreach.call_count == before

    @pytest.mark.asyncio
    async def test_down_keeps_the_base_cooldown_and_the_exhausted_escalation(self):
        outreach = AsyncMock()
        reg, runner = _registry(outreach), _Runner()
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        started = reg._episode_start["cleanup"]
        reg._backoff["cleanup"] = 7200
        # At DOWN a grown back-off is ignored, and nothing doubles.
        runner.cleanup_rc = 2
        first = await _tick(reg, ProbeStatus.DOWN, runner, elapsed=1801)
        second = await _tick(reg, ProbeStatus.DOWN, runner, elapsed=1801)
        assert first.executed and second.executed and reg._backoff["cleanup"] == 7200
        exhausted = await _tick(reg, ProbeStatus.DOWN, runner, elapsed=1801)
        assert not exhausted.executed and "Max attempts" in exhausted.message
        assert [c.args[0] for c in outreach.call_args_list] == ["critical"]
        assert reg._episode_start["cleanup"] == started

    @pytest.mark.asyncio
    async def test_a_failed_run_is_retried_at_the_base_cooldown(self):
        reg, runner = _registry(AsyncMock()), _Runner()
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        reg._backoff["cleanup"] = 7200
        runner.cleanup_rc = 2
        failed = await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=7201)
        assert failed.executed and failed.success is False
        assert reg._backoff["cleanup"] == 14_400
        runner.cleanup_rc = 0
        # 1,801 s is past the base cooldown and far inside the back-off.
        retried = await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        assert retried.executed
        # A retry after a failure is not "ineffective": nothing doubled for it.
        assert reg._backoff["cleanup"] == 14_400

    @pytest.mark.asyncio
    async def test_an_action_without_the_flag_behaves_as_before(self):
        outreach = AsyncMock()
        reg, runner = _registry(outreach, backoff_when_ineffective=False), _Runner()
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        ran = await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        assert ran.executed
        await _tick(reg, ProbeStatus.HEALTHY, runner)
        # HEALTHY keeps the last run, so a relapse inside the cooldown waits.
        held = await _tick(reg, ProbeStatus.DEGRADED, runner)
        assert not held.executed and "cooldown" in held.message.lower()
        assert not reg._backoff and not reg._episode_start and not reg._notice_tasks
        outreach.assert_not_called()
        assert "report" not in runner.commands


class TestIneffectiveNotice:
    @pytest.mark.asyncio
    async def test_one_notice_per_episode_with_the_listing(self, monkeypatch):
        from zoneinfo import ZoneInfo

        import genesis.util.tz as tz

        monkeypatch.setattr(tz, "_USER_TZ", ZoneInfo("Asia/Tokyo"))
        outreach = AsyncMock()
        reg, runner = _registry(outreach), _Runner()
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        started = reg._episode_start["cleanup"]
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        outreach.assert_called_once()
        severity, key, body = outreach.call_args.args
        # No HEALTHY reading yet: the episode began at server start.
        assert severity == "notice-after-start"
        assert key == f"cleanup:{started.isoformat()}"
        local = started.astimezone(ZoneInfo("Asia/Tokyo"))
        assert body.splitlines() == [
            f"Since {local:%H:%M} JST, disk is at 87.3%. "
            "Automatic cleanup ran and it is still above 85%.",
            "Largest directories under the home directory (paths are relative to it):",
            "REPORT: 6.00 GB a/big",
            "REPORT: 2.00 GB b/mid",
            "UVCACHE: 40.0 MB .cache/uv",
        ]
        # The next ineffective evaluation doubles again and sends nothing more.
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=3601)
        assert reg._backoff["cleanup"] == 7200
        outreach.assert_called_once()

    @pytest.mark.asyncio
    async def test_an_episode_after_a_healthy_reading_sends_the_plain_notice(self):
        outreach = AsyncMock()
        reg, runner = _registry(outreach), _Runner()
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        await _tick(reg, ProbeStatus.HEALTHY, runner)
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        assert [c.args[0] for c in outreach.call_args_list] == ["notice-after-start", "notice"]
        first, second = (c.args[1] for c in outreach.call_args_list)
        assert first != second

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("report_rc", "report_out", "expected"),
        [
            (1, _LISTING, ["size listing unavailable", "UVCACHE: unknown"]),
            (0, b"DISK: 87.3% used\n", ["size listing unavailable", "UVCACHE: unknown"]),
            (0, b"REPORT: size listing timed out\nUVCACHE: unknown\n",
             ["REPORT: size listing timed out", "UVCACHE: unknown"]),
        ],
    )
    async def test_a_listing_that_fails_still_sends_the_notice(self, report_rc, report_out, expected):
        outreach = AsyncMock()
        reg = _registry(outreach)
        runner = _Runner(report_rc=report_rc, report_out=report_out)
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        assert outreach.call_args.args[2].splitlines()[2:] == expected

    @pytest.mark.asyncio
    async def test_the_listing_gets_its_own_time_limit(self):
        reg, runner = _registry(AsyncMock(), timeout_s=300), _Runner()
        limits = []
        real_wait_for = asyncio.wait_for

        async def recording(awaitable, timeout):
            limits.append(timeout)
            return await real_wait_for(awaitable, timeout)

        with patch("genesis.autonomy.remediation.asyncio.wait_for", recording):
            await _tick(reg, ProbeStatus.DEGRADED, runner)
            await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        assert limits == [300, 300, 7260]

    @pytest.mark.asyncio
    async def test_a_notice_that_could_not_be_queued_is_tried_again(self):
        outreach = AsyncMock(side_effect=[RuntimeError("queue down"), None])
        reg, runner = _registry(outreach), _Runner()
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        assert outreach.call_count == 1 and "cleanup" not in reg._notified
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=3601)
        assert outreach.call_count == 2 and "cleanup" in reg._notified

    @pytest.mark.asyncio
    async def test_an_episode_that_ends_while_the_listing_runs_sends_nothing(self):
        outreach = AsyncMock()
        reg, runner = _registry(outreach), _Runner()
        runner.hold = asyncio.Event()
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801, settle=False)
        task = reg._notice_tasks["cleanup"]  # the listing is in flight
        await _tick(reg, ProbeStatus.HEALTHY, runner, settle=False)
        runner.hold.set()
        with patch("asyncio.create_subprocess_exec", runner):
            await task
        assert "report" in runner.commands
        outreach.assert_not_called()
        assert "cleanup" not in reg._notified and "cleanup" not in reg._notice_tasks

    @pytest.mark.asyncio
    async def test_one_listing_at_a_time(self):
        outreach = AsyncMock()
        reg, runner = _registry(outreach), _Runner()
        runner.hold = asyncio.Event()
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801, settle=False)
        task = reg._notice_tasks["cleanup"]
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=3601, settle=False)
        assert reg._notice_tasks["cleanup"] is task and reg._backoff["cleanup"] == 7200
        runner.hold.set()
        await task
        assert runner.commands.count("report") == 1
        outreach.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_disk_the_cleanup_relieved_gets_no_notice(self):
        # The probe read 87.3% before the run; the listing, after it, reads 80%.
        outreach = AsyncMock()
        reg = _registry(outreach)
        runner = _Runner(report_out=b"DISK: 80.0% used\n" + _LISTING.split(b"\n", 1)[1])
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        assert "report" in runner.commands
        outreach.assert_not_called()
        # Not marked notified: if the disk climbs again in this episode, it may.
        assert "cleanup" not in reg._notified

    @pytest.mark.asyncio
    async def test_the_notice_states_the_reading_taken_after_the_cleanup(self):
        outreach = AsyncMock()
        reg = _registry(outreach)
        runner = _Runner(report_out=b"DISK: 88.1% used\n" + _LISTING.split(b"\n", 1)[1])
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        assert "disk is at 88.1%." in outreach.call_args.args[2].splitlines()[0]

    @pytest.mark.asyncio
    async def test_a_line_the_content_scan_flags_is_left_out_not_the_notice(self):
        outreach = AsyncMock()
        reg = _registry(outreach)
        runner = _Runner(report_out=_LISTING + b"REPORT: 1.00 GB backups/192.168.1.20\n")
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        body = outreach.call_args.args[2]
        assert "192.168.1.20" not in body and "REPORT: 6.00 GB a/big" in body
        assert body.splitlines()[-1].startswith("1 line(s) left out")
        assert scan_outbound(body).safe

    @pytest.mark.asyncio
    async def test_a_held_back_notice_leaves_the_episode_eligible(self):
        # The route returns False when it held the notice back after a restart.
        outreach = AsyncMock(side_effect=[False, True])
        reg, runner = _registry(outreach), _Runner()
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        assert outreach.call_count == 1 and "cleanup" not in reg._notified
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=3601)
        assert outreach.call_count == 2 and "cleanup" in reg._notified

    @pytest.mark.asyncio
    async def test_aclose_stops_a_listing_in_flight_and_its_process(self):
        outreach = AsyncMock()
        reg, runner = _registry(outreach), _Runner()
        runner.hold = asyncio.Event()
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801, settle=False)
        task = reg._notice_tasks["cleanup"]
        await reg.aclose()
        assert task.cancelled() and not reg._notice_tasks
        runner.procs[-1].kill.assert_called_once()
        outreach.assert_not_called()
        await reg.aclose()  # nothing in flight: a no-op

    @pytest.mark.asyncio
    async def test_no_notice_starts_after_aclose(self):
        # A tick still mid-flight at shutdown reaches an ineffective run after
        # aclose(): it starts no listing.
        outreach = AsyncMock()
        reg, runner = _registry(outreach), _Runner()
        await _tick(reg, ProbeStatus.DEGRADED, runner)
        await reg.aclose()
        await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
        assert not reg._notice_tasks and "report" not in runner.commands
        outreach.assert_not_called()

    @pytest.mark.asyncio
    async def test_without_an_outreach_route_it_warns_once_per_episode(self, caplog):
        reg, runner = _registry(None), _Runner()
        with caplog.at_level("WARNING", logger="genesis.autonomy.remediation"):
            await _tick(reg, ProbeStatus.DEGRADED, runner)
            await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=1801)
            await _tick(reg, ProbeStatus.DEGRADED, runner, elapsed=3601)
        assert reg._backoff["cleanup"] == 7200  # two ineffective evaluations
        warned = [r for r in caplog.records if "no notice" in r.getMessage()]
        assert len(warned) == 1
        assert not reg._notice_tasks and "report" not in runner.commands


class TestDiskCleanupDefaults:
    def test_only_disk_cleanup_backs_off_and_it_reports_through_the_reclaim_script(self):
        flagged = [a for a in DEFAULT_REMEDIATIONS if a.backoff_when_ineffective]
        assert [a.name for a in flagged] == ["disk_cleanup"]
        (action,) = flagged
        assert action.report_command[-1] == "--report-largest"
        assert action.report_command[:-1] == action.command[:2]
        assert [a.name for a in DEFAULT_REMEDIATIONS if a.report_command] == ["disk_cleanup"]
