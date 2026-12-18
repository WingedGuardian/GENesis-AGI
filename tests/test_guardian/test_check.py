"""Tests for Guardian main check logic."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.guardian.alert.telegram import STALE_SENTINEL
from genesis.guardian.check import (
    _GATE1_LABEL,
    _GATE2_LABEL,
    _GATE_WAIT_DEADLINE_S,
    _build_dispatcher,
    _build_provisioning_adapter,
    _check_storage_pool_and_alert,
    _execute_recovery_with_approval,
    _gate_to_wait,
    _handle_cc_resolved,
    _handle_confirmed_dead,
    _handle_healthy,
    _maintain_snapshots,
    _write_guardian_heartbeat,
    run_check,
)
from genesis.guardian.config import GuardianConfig
from genesis.guardian.diagnosis import DiagnosisEngine, DiagnosisResult, RecoveryAction
from genesis.guardian.health_signals import HealthSnapshot, PauseState, SignalResult
from genesis.guardian.pool import StoragePoolStatus
from genesis.guardian.state_machine import ConfirmationStateMachine, GuardianState


@pytest.fixture(autouse=True)
def _no_container_cgroup_access(monkeypatch):
    """``run_check`` runs the container-swap reconciler, which reads (and can
    write) the container's ``memory.swap.max`` through ``sudo``. That acts on
    the machine the test runs on, so it is a no-op here; the reconciler has its
    own tests (``tests/test_guardian/test_swap_watch.py``)."""
    monkeypatch.setattr("genesis.guardian.check._check_container_swap_and_alert", AsyncMock())


@pytest.fixture
def config(tmp_path: Path) -> GuardianConfig:
    cfg = GuardianConfig()
    cfg.state_dir = str(tmp_path / "guardian-state")
    return cfg


def _healthy_snapshot() -> HealthSnapshot:
    return HealthSnapshot(
        signals={
            name: SignalResult(name, True, 1.0, "ok", "t")
            for name in [
                "container_exists",
                "icmp_reachable",
                "health_api",
                "heartbeat_canary",
                "log_freshness",
            ]
        },
        pause_state=PauseState(paused=False),
    )


class TestBuildDispatcher:
    def test_no_credentials(self) -> None:
        config = GuardianConfig()
        dispatcher = _build_dispatcher(config)
        assert len(dispatcher._channels) == 0

    def test_with_credentials(self) -> None:
        config = GuardianConfig()
        config.alert.telegram_bot_token = "test-token"
        config.alert.telegram_chat_id = "12345"
        dispatcher = _build_dispatcher(config)
        assert len(dispatcher._channels) == 1


class TestWriteGuardianHeartbeat:
    @pytest.mark.asyncio
    async def test_writes_heartbeat(self) -> None:
        config = GuardianConfig()
        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (b"", b"")
        mock_proc.returncode = 0
        mock_proc.pid = 9999

        with patch(
            "asyncio.create_subprocess_exec",
            return_value=mock_proc,
        ) as mock_create:
            await _write_guardian_heartbeat(config)
        mock_create.assert_called_once()
        # Verify stdin was provided with heartbeat data
        call_kwargs = mock_create.call_args
        assert call_kwargs.kwargs.get("stdin") is not None


class TestHandleHealthy:
    @pytest.mark.asyncio
    async def test_does_not_write_heartbeat_directly(self, config: GuardianConfig) -> None:
        """_handle_healthy must NOT call the heartbeat — run_check owns it."""
        snapshots = MagicMock()
        snapshots.prune = AsyncMock(return_value=0)

        with patch(
            "genesis.guardian.check._write_guardian_heartbeat",
            AsyncMock(),
        ) as mock_hb:
            await _handle_healthy(config, snapshots)
        mock_hb.assert_not_called()

    @pytest.mark.asyncio
    async def test_handle_healthy_no_longer_prunes(self, config: GuardianConfig) -> None:
        """Prune moved to _maintain_snapshots (runs for ALL states)."""
        snapshots = MagicMock()
        snapshots.prune = AsyncMock(return_value=0)
        snapshots.enforce_expiry_policy = AsyncMock(return_value=True)

        await _handle_healthy(config, snapshots)
        snapshots.prune.assert_not_called()


class TestMaintainSnapshots:
    @pytest.mark.asyncio
    async def test_prunes_when_due(self, config: GuardianConfig) -> None:
        snapshots = MagicMock()
        snapshots.prune = AsyncMock(return_value=2)
        snapshots.enforce_expiry_policy = AsyncMock(return_value=True)

        await _maintain_snapshots(config, snapshots)
        # No marker file exists = overdue → prune runs; expiry always enforced.
        snapshots.prune.assert_called_once()
        snapshots.enforce_expiry_policy.assert_called_once()

    @pytest.mark.asyncio
    async def test_skips_all_work_when_not_due(
        self,
        config: GuardianConfig,
    ) -> None:
        """Within the 24h throttle window, neither expiry nor prune runs — the
        marker gate avoids a per-tick incus subprocess."""
        from datetime import UTC, datetime

        marker = config.state_path / ".last_prune"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(datetime.now(UTC).isoformat())  # fresh → not due

        snapshots = MagicMock()
        snapshots.prune = AsyncMock(return_value=0)
        snapshots.enforce_expiry_policy = AsyncMock(return_value=True)

        await _maintain_snapshots(config, snapshots)
        snapshots.enforce_expiry_policy.assert_not_called()
        snapshots.prune.assert_not_called()

    @pytest.mark.asyncio
    async def test_prune_failure_does_not_stop_marker_write(
        self,
        config: GuardianConfig,
    ) -> None:
        """A prune exception is swallowed and the marker still advances (no
        tight-loop retry storm on a persistently failing incus)."""
        snapshots = MagicMock()
        snapshots.enforce_expiry_policy = AsyncMock(return_value=True)
        snapshots.prune = AsyncMock(side_effect=RuntimeError("incus down"))

        await _maintain_snapshots(config, snapshots)
        assert (config.state_path / ".last_prune").exists()


class TestStoragePoolAlert:
    @pytest.mark.asyncio
    async def test_crit_alerts_and_persists_state(self, config: GuardianConfig) -> None:
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock(return_value=True)
        status = StoragePoolStatus(detected=True, data_pct=95.0, metadata_pct=30.0)

        with patch("genesis.guardian.check.measure_storage_pool", AsyncMock(return_value=status)):
            await _check_storage_pool_and_alert(config, dispatcher)

        dispatcher.send.assert_called_once()
        alert = dispatcher.send.call_args.args[0]
        assert alert.severity.value == "critical"
        assert (config.state_path / "pool_alert_state.json").exists()

    @pytest.mark.asyncio
    async def test_sustained_tier_does_not_double_alert(self, config: GuardianConfig) -> None:
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock(return_value=True)
        status = StoragePoolStatus(detected=True, data_pct=95.0)

        with patch("genesis.guardian.check.measure_storage_pool", AsyncMock(return_value=status)):
            await _check_storage_pool_and_alert(config, dispatcher)  # first: alerts
            await _check_storage_pool_and_alert(config, dispatcher)  # same tier, within interval
        # Only the first tick alerts; the second is suppressed by hysteresis.
        assert dispatcher.send.call_count == 1

    @pytest.mark.asyncio
    async def test_undetected_pool_never_alerts(self, config: GuardianConfig) -> None:
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock(return_value=True)
        status = StoragePoolStatus(detected=False, detail="not lvm")

        with patch("genesis.guardian.check.measure_storage_pool", AsyncMock(return_value=status)):
            await _check_storage_pool_and_alert(config, dispatcher)
        dispatcher.send.assert_not_called()

    @pytest.mark.asyncio
    async def test_disabled_short_circuits(self, config: GuardianConfig) -> None:
        config.storage_pool.enabled = False
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock(return_value=True)
        called = MagicMock()
        with patch("genesis.guardian.check.measure_storage_pool", called):
            await _check_storage_pool_and_alert(config, dispatcher)
        called.assert_not_called()


def _btrfs_pool(pct: float) -> StoragePoolStatus:
    return StoragePoolStatus(detected=True, pool_used_pct=pct)


def _lvm(data: float | None, meta: float | None) -> StoragePoolStatus:
    return StoragePoolStatus(detected=True, data_pct=data, metadata_pct=meta)


class TestStoragePoolExitMargin:
    """A pool hovering at a line pages once: a tier is left only once the
    reading is ``exit_margin_pct`` points below its line (default 5)."""

    @staticmethod
    def _dispatcher() -> MagicMock:
        d = MagicMock()
        d.send = AsyncMock(return_value=True)
        return d

    async def _tick(self, config, dispatcher, status, **kw) -> None:
        with patch("genesis.guardian.check.measure_storage_pool", AsyncMock(return_value=status)):
            await _check_storage_pool_and_alert(config, dispatcher, **kw)

    @pytest.mark.asyncio
    async def test_reading_hovering_at_the_line_pages_once(self, config: GuardianConfig) -> None:
        dispatcher = self._dispatcher()
        for pct in (75.2, 74.8, 75.1, 74.6, 75.3, 74.9, 75.0, 74.7):
            await self._tick(config, dispatcher, _btrfs_pool(pct))
        titles = [c.args[0].title for c in dispatcher.send.call_args_list]
        assert titles == ["Storage pool WARN"], titles

    @pytest.mark.asyncio
    async def test_a_tick_with_no_readable_percentage_is_no_signal(
        self, config: GuardianConfig
    ) -> None:
        """A detected pool whose report has no readable percentage neither clears
        nor re-arms the held tier: it is skipped like an undetected one."""
        dispatcher = self._dispatcher()
        state = config.state_path / "pool_alert_state.json"
        await self._tick(config, dispatcher, _lvm(76.0, 10.0))  # data warn: pages
        before = state.read_text()
        await self._tick(config, dispatcher, _lvm(None, None))  # nothing readable
        assert state.read_text() == before
        await self._tick(config, dispatcher, _lvm(73.0, 10.0))  # held at warn
        titles = [c.args[0].title for c in dispatcher.send.call_args_list]
        assert titles == ["Storage pool WARN"], titles

    @pytest.mark.asyncio
    async def test_recovers_once_below_the_margin(self, config: GuardianConfig) -> None:
        dispatcher = self._dispatcher()
        for pct in (76.0, 71.0, 69.9):
            await self._tick(config, dispatcher, _btrfs_pool(pct))
        alerts = [c.args[0] for c in dispatcher.send.call_args_list]
        assert [a.title for a in alerts] == ["Storage pool WARN", "Storage pool recovered"]
        assert "pool recovered" not in alerts[1].body  # the title names what recovered
        assert alerts[1].body.startswith("recovered (warn→ok)")

    @pytest.mark.asyncio
    async def test_zero_margin_restores_crossing_behaviour(self, config: GuardianConfig) -> None:
        config.storage_pool.exit_margin_pct = 0
        dispatcher = self._dispatcher()
        for pct in (76.0, 74.0, 76.0):
            await self._tick(config, dispatcher, _btrfs_pool(pct))
        assert dispatcher.send.call_count == 3

    @pytest.mark.asyncio
    async def test_held_tier_reminder_says_what_was_measured(self, config: GuardianConfig) -> None:
        """A sustained reminder while the margin holds the tier names the measured
        tier, and its severity follows the measurement, not the hold."""
        dispatcher = self._dispatcher()
        await self._tick(config, dispatcher, _btrfs_pool(93.0))  # crit
        state = config.state_path / "pool_alert_state.json"
        data = json.loads(state.read_text())
        data["last_alert_at"] = "2000-01-01T00:00:00+00:00"  # reminder due
        state.write_text(json.dumps(data))
        await self._tick(config, dispatcher, _btrfs_pool(90.0))  # held at crit by the margin
        reminder = dispatcher.send.call_args_list[-1].args[0]
        assert reminder.title == "Storage pool CRIT"
        assert reminder.severity.value == "warning"
        assert "measured high; held at crit" in reminder.body
        assert "near exhaustion" not in reminder.body

    @pytest.mark.asyncio
    async def test_no_reminder_while_the_reading_is_under_every_line(
        self, config: GuardianConfig
    ) -> None:
        """A tier held only by the margin, with the reading back under the warn
        line, sends no 6-hourly reminder and keeps its reminder clock; once the
        reading is over the line again the reminder goes out."""
        dispatcher = self._dispatcher()
        state = config.state_path / "pool_alert_state.json"
        await self._tick(config, dispatcher, _btrfs_pool(76.0))  # warn: pages
        data = json.loads(state.read_text())
        data["last_alert_at"] = "2000-01-01T00:00:00+00:00"  # reminder due
        state.write_text(json.dumps(data))

        await self._tick(config, dispatcher, _btrfs_pool(73.0))  # held at warn, measured ok
        assert dispatcher.send.call_count == 1
        after = json.loads(state.read_text())
        assert after["tier"] == "warn"
        assert after["last_alert_at"] == "2000-01-01T00:00:00+00:00"

        await self._tick(config, dispatcher, _btrfs_pool(75.5))  # over the line again
        assert dispatcher.send.call_count == 2
        reminder = dispatcher.send.call_args_list[-1].args[0]
        assert reminder.title == "Storage pool WARN"
        assert reminder.body.startswith("sustained warn")

    @pytest.mark.asyncio
    async def test_held_crit_does_not_propose_provisioning(self, config: GuardianConfig) -> None:
        dispatcher = self._dispatcher()
        with patch("genesis.guardian.check._maybe_propose_provisioning", AsyncMock()) as propose:
            await self._tick(config, dispatcher, _btrfs_pool(93.0), genesis_down=True)
            await self._tick(config, dispatcher, _btrfs_pool(90.0), genesis_down=True)
        assert propose.call_count == 1  # only the measured-crit tick

    @pytest.mark.asyncio
    async def test_state_file_without_axes_neither_pages_nor_clears(
        self, config: GuardianConfig
    ) -> None:
        """A state file written before per-axis tiers: every axis starts at the
        recorded tier, so the upgrade tick is silent at a reading within the margin."""
        state = config.state_path / "pool_alert_state.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"tier": "warn", "last_alert_at": _now_iso()}))
        dispatcher = self._dispatcher()
        await self._tick(config, dispatcher, _btrfs_pool(73.0))
        dispatcher.send.assert_not_called()
        assert json.loads(state.read_text())["axes"] == {"pool_used": "warn"}

    @pytest.mark.asyncio
    async def test_rise_on_another_axis_pages_while_one_is_held(
        self, config: GuardianConfig
    ) -> None:
        dispatcher = self._dispatcher()
        await self._tick(config, dispatcher, _lvm(76.0, 10.0))  # data warn: pages
        await self._tick(config, dispatcher, _lvm(72.0, 10.0))  # data held at warn
        await self._tick(config, dispatcher, _lvm(72.0, 61.0))  # metadata rises to warn
        alerts = [c.args[0] for c in dispatcher.send.call_args_list]
        assert len(alerts) == 2, [a.body for a in alerts]
        assert alerts[1].body.startswith("metadata rose ok→warn")

    @pytest.mark.asyncio
    async def test_blind_axis_does_not_hold_a_tier(self, config: GuardianConfig) -> None:
        """Unlike RAM, the pool watch has no bound on a blind hold, so an axis with
        no reading reads ok, as it always did."""
        dispatcher = self._dispatcher()
        await self._tick(config, dispatcher, _lvm(10.0, 85.0))  # metadata crit
        await self._tick(config, dispatcher, _lvm(10.0, None))  # metadata unreadable
        alerts = [c.args[0] for c in dispatcher.send.call_args_list]
        assert [a.title for a in alerts] == ["Storage pool CRIT", "Storage pool recovered"]

    @pytest.mark.asyncio
    async def test_unusable_tier_and_timestamp_in_state(self, config: GuardianConfig) -> None:
        state = config.state_path / "pool_alert_state.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"tier": ["warn"], "last_alert_at": 12}))
        dispatcher = self._dispatcher()
        await self._tick(config, dispatcher, _btrfs_pool(76.0))
        assert [c.args[0].title for c in dispatcher.send.call_args_list] == ["Storage pool WARN"]

    @pytest.mark.asyncio
    async def test_failed_lvs_tick_at_a_steady_tier_is_silent(self, config: GuardianConfig) -> None:
        """A failed ``lvs`` leaves only ``pool_used`` for a tick; the LVM axes
        coming back at the same tier are not a rise."""
        dispatcher = self._dispatcher()
        await self._tick(config, dispatcher, _lvm(76.0, 10.0))
        await self._tick(config, dispatcher, _btrfs_pool(76.0))
        await self._tick(config, dispatcher, _lvm(76.0, 10.0))
        assert [c.args[0].title for c in dispatcher.send.call_args_list] == ["Storage pool WARN"]

    @pytest.mark.asyncio
    async def test_held_axis_survives_a_tick_on_the_other_axis_set(
        self, config: GuardianConfig
    ) -> None:
        dispatcher = self._dispatcher()
        await self._tick(config, dispatcher, _lvm(76.0, 10.0))  # data warn
        await self._tick(config, dispatcher, _lvm(73.0, 10.0))  # held
        await self._tick(config, dispatcher, _btrfs_pool(76.0))  # lvs failed: still warn
        await self._tick(config, dispatcher, _lvm(73.0, 10.0))  # still held, no page
        assert dispatcher.send.call_count == 1
        axes = json.loads((config.state_path / "pool_alert_state.json").read_text())["axes"]
        assert axes["data"] == "warn"

    @pytest.mark.asyncio
    async def test_all_invalid_axes_seed_from_the_tier(self, config: GuardianConfig) -> None:
        state = config.state_path / "pool_alert_state.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"tier": "warn", "axes": {"pool_used": 3}, "last_alert_at": _now_iso()}))
        dispatcher = self._dispatcher()
        await self._tick(config, dispatcher, _btrfs_pool(73.0))  # within the margin: held
        dispatcher.send.assert_not_called()

    @pytest.mark.asyncio
    async def test_corrupt_axes_in_state_are_ignored(self, config: GuardianConfig) -> None:
        state = config.state_path / "pool_alert_state.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"tier": "ok", "axes": {"pool_used": "bogus"}}))
        dispatcher = self._dispatcher()
        await self._tick(config, dispatcher, _btrfs_pool(76.0))
        assert [c.args[0].title for c in dispatcher.send.call_args_list] == ["Storage pool WARN"]


def _prov_cfg(config: GuardianConfig) -> GuardianConfig:
    config.provisioning.enabled = True
    config.provisioning.api_host = "10.0.0.9"
    config.provisioning.node = "pve"
    config.provisioning.vmid = 100
    return config


class TestBuildProvisioningAdapter:
    def test_disabled_returns_none(self, config: GuardianConfig) -> None:
        assert _build_provisioning_adapter(config) is None

    def test_enabled_but_unconfigured_returns_none(self, config: GuardianConfig) -> None:
        config.provisioning.enabled = True  # api_host/node/vmid still unset
        assert _build_provisioning_adapter(config) is None

    def test_env_tokens_build_adapter(
        self,
        config: GuardianConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _prov_cfg(config)
        monkeypatch.setenv("PROXMOX_AUDIT_TOKEN", "aud-tok")
        monkeypatch.setenv("PROXMOX_PROVISION_TOKEN", "prov-tok")
        monkeypatch.setenv("PROXMOX_BACKUP_TOKEN", "bak-tok")
        adapter = _build_provisioning_adapter(config)
        assert adapter is not None
        assert adapter._audit == "aud-tok"
        assert adapter._provision == "prov-tok"
        assert adapter._backup == "bak-tok"

    def test_missing_backup_token_degrades_not_fails(
        self,
        config: GuardianConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No backup token → adapter still builds; only backup verbs refuse."""
        _prov_cfg(config)
        monkeypatch.setenv("PROXMOX_AUDIT_TOKEN", "aud-tok")
        monkeypatch.setenv("PROXMOX_PROVISION_TOKEN", "prov-tok")
        monkeypatch.delenv("PROXMOX_BACKUP_TOKEN", raising=False)
        adapter = _build_provisioning_adapter(config)
        assert adapter is not None
        assert adapter._backup == ""

    def test_audit_only_is_readonly_adapter(
        self,
        config: GuardianConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _prov_cfg(config)
        monkeypatch.setenv("PROXMOX_AUDIT_TOKEN", "aud-tok")
        monkeypatch.delenv("PROXMOX_PROVISION_TOKEN", raising=False)
        # Isolate from a real host secrets.env that might carry a provision token.
        with patch("genesis.guardian.check.load_secrets", return_value={}):
            adapter = _build_provisioning_adapter(config)
        assert adapter is not None
        assert adapter._audit == "aud-tok"
        assert adapter._provision == ""

    def test_no_tokens_anywhere_returns_none(
        self,
        config: GuardianConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _prov_cfg(config)
        monkeypatch.delenv("PROXMOX_AUDIT_TOKEN", raising=False)
        monkeypatch.delenv("PROXMOX_PROVISION_TOKEN", raising=False)
        with patch("genesis.guardian.check.load_secrets", return_value={}):
            assert _build_provisioning_adapter(config) is None


class TestProvisioningProposeHook:
    """The autonomous propose only fires on a CRITICAL pool AND Genesis down."""

    @pytest.mark.asyncio
    async def test_crit_and_genesis_down_proposes(self, config: GuardianConfig) -> None:
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock(return_value=True)
        status = StoragePoolStatus(detected=True, data_pct=95.0)
        with (
            patch("genesis.guardian.check.measure_storage_pool", AsyncMock(return_value=status)),
            patch("genesis.guardian.check._maybe_propose_provisioning", AsyncMock()) as propose,
        ):
            await _check_storage_pool_and_alert(config, dispatcher, genesis_down=True)
        propose.assert_called_once()

    @pytest.mark.asyncio
    async def test_crit_but_genesis_up_does_not_propose(self, config: GuardianConfig) -> None:
        from genesis.guardian.capacity_pressure import read_alerts

        dispatcher = MagicMock()
        dispatcher.send = AsyncMock(return_value=True)
        status = StoragePoolStatus(detected=True, data_pct=95.0)
        with (
            patch("genesis.guardian.check.measure_storage_pool", AsyncMock(return_value=status)),
            patch("genesis.guardian.check._maybe_propose_provisioning", AsyncMock()) as propose,
        ):
            await _check_storage_pool_and_alert(config, dispatcher, genesis_down=False)
        propose.assert_not_called()
        reports = read_alerts(config.shared_path)
        assert len(reports) == 1
        assert reports[0]["guardian_pressure"]["used_pct"] == {"data": 95.0}

    @pytest.mark.asyncio
    async def test_warn_tier_never_proposes_even_if_down(self, config: GuardianConfig) -> None:
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock(return_value=True)
        status = StoragePoolStatus(detected=True, data_pct=80.0)  # warn, not crit
        with (
            patch("genesis.guardian.check.measure_storage_pool", AsyncMock(return_value=status)),
            patch("genesis.guardian.check._maybe_propose_provisioning", AsyncMock()) as propose,
        ):
            await _check_storage_pool_and_alert(config, dispatcher, genesis_down=True)
        propose.assert_not_called()


class TestRunCheck:
    @pytest.mark.asyncio
    async def test_healthy_cycle(self, config: GuardianConfig) -> None:
        """Full healthy cycle: collect signals → HEALTHY → write heartbeat → save state."""
        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_healthy_snapshot()),
            ),
            patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
            patch("genesis.guardian.check.load_secrets", return_value={}),
        ):
            await run_check(config)

        # State file should exist after run
        state_file = config.state_path / "state.json"
        assert state_file.exists()

    @pytest.mark.asyncio
    async def test_writes_heartbeat_on_healthy(self, config: GuardianConfig) -> None:
        """Successful HEALTHY check cycle writes heartbeat once."""
        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_healthy_snapshot()),
            ),
            patch(
                "genesis.guardian.check._write_guardian_heartbeat",
                AsyncMock(),
            ) as mock_hb,
            patch("genesis.guardian.check.load_secrets", return_value={}),
        ):
            await run_check(config)
        mock_hb.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_writes_heartbeat_on_signal_dropped(self, config: GuardianConfig) -> None:
        """SIGNAL_DROPPED is still a successful cycle — heartbeat fires."""
        dead_snapshot = HealthSnapshot(
            signals={
                "container_exists": SignalResult("container_exists", False, 1.0, "down", "t"),
                "icmp_reachable": SignalResult("icmp_reachable", False, 1.0, "down", "t"),
                "health_api": SignalResult("health_api", True, 1.0, "ok", "t"),
                "heartbeat_canary": SignalResult("heartbeat_canary", True, 1.0, "ok", "t"),
                "log_freshness": SignalResult("log_freshness", True, 1.0, "ok", "t"),
            },
            pause_state=PauseState(paused=False),
        )
        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=dead_snapshot),
            ),
            patch(
                "genesis.guardian.check._write_guardian_heartbeat",
                AsyncMock(),
            ) as mock_hb,
            patch("genesis.guardian.check.load_secrets", return_value={}),
        ):
            await run_check(config)
        mock_hb.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_heartbeat_is_written_before_snapshot_maintenance(
        self, config: GuardianConfig,
    ) -> None:
        """A slow (or failing) snapshot-maintenance pass must not delay the
        liveness heartbeat past the watchdog threshold."""
        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_healthy_snapshot()),
            ),
            patch(
                "genesis.guardian.check._write_guardian_heartbeat",
                AsyncMock(),
            ) as mock_hb,
            patch(
                "genesis.guardian.check._maintain_snapshots",
                AsyncMock(side_effect=RuntimeError("slow window pass")),
            ),
            patch("genesis.guardian.check.load_secrets", return_value={}),
            pytest.raises(RuntimeError, match="slow window pass"),
        ):
            await run_check(config)
        mock_hb.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_does_not_write_heartbeat_on_crash(self, config: GuardianConfig) -> None:
        """If _check_cycle raises, heartbeat must NOT fire — Guardian failure
        should be visible to Genesis-side monitoring."""
        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(side_effect=RuntimeError("boom")),
            ),
            patch(
                "genesis.guardian.check._write_guardian_heartbeat",
                AsyncMock(),
            ) as mock_hb,
            patch("genesis.guardian.check.load_secrets", return_value={}),
            pytest.raises(RuntimeError, match="boom"),
        ):
            await run_check(config)
        mock_hb.assert_not_called()

    @pytest.mark.asyncio
    async def test_state_persists_across_runs(self, config: GuardianConfig) -> None:
        """State should persist between invocations."""
        dead_snapshot = HealthSnapshot(
            signals={
                "container_exists": SignalResult("container_exists", False, 1.0, "down", "t"),
                "icmp_reachable": SignalResult("icmp_reachable", False, 1.0, "down", "t"),
                "health_api": SignalResult("health_api", True, 1.0, "ok", "t"),
                "heartbeat_canary": SignalResult("heartbeat_canary", True, 1.0, "ok", "t"),
                "log_freshness": SignalResult("log_freshness", True, 1.0, "ok", "t"),
            },
            pause_state=PauseState(paused=False),
        )

        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=dead_snapshot),
            ),
            patch("genesis.guardian.check.load_secrets", return_value={}),
        ):
            await run_check(config)

        # First run should move to SIGNAL_DROPPED
        import json

        state = json.loads((config.state_path / "state.json").read_text())
        assert state["current_state"] == "signal_dropped"

    @pytest.mark.asyncio
    async def test_saves_state_on_error(self, config: GuardianConfig) -> None:
        """State should be saved even if check_cycle raises."""
        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(side_effect=RuntimeError("boom")),
            ),
            patch("genesis.guardian.check.load_secrets", return_value={}),
            pytest.raises(RuntimeError, match="boom"),
        ):
            await run_check(config)

        # State file should still be written
        state_file = config.state_path / "state.json"
        assert state_file.exists()


def _dead_snapshot() -> HealthSnapshot:
    """Container/probe failure — not all_alive."""
    return HealthSnapshot(
        signals={
            "container_exists": SignalResult("container_exists", False, 1.0, "down", "t"),
            "icmp_reachable": SignalResult("icmp_reachable", False, 1.0, "down", "t"),
            "health_api": SignalResult("health_api", False, 1.0, "down", "t"),
            "heartbeat_canary": SignalResult("heartbeat_canary", True, 1.0, "ok", "t"),
            "log_freshness": SignalResult("log_freshness", True, 1.0, "ok", "t"),
        },
        pause_state=PauseState(paused=False),
    )


def _now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()


def _cc_unavailable_diagnosis() -> DiagnosisResult:
    """The escalate/cc-unavailable diagnosis that storms today."""
    return DiagnosisResult(
        likely_cause="CC diagnosis unavailable — cannot determine root cause safely",
        confidence_pct=0,
        evidence=[],
        recommended_action=RecoveryAction.ESCALATE,
        reasoning="CC unavailable",
        source="cc_unavailable",
    )


def _resolved_diagnosis() -> DiagnosisResult:
    """CC reports it already fixed the issue (outcome=resolved)."""
    return DiagnosisResult(
        likely_cause="transient blip",
        confidence_pct=90,
        evidence=[],
        recommended_action=RecoveryAction.RESTART_SERVICES,
        reasoning="CC self-resolved",
        source="cc",
        outcome="resolved",
        actions_taken=["restart_services"],
    )


def _proposed_diagnosis(
    action: RecoveryAction = RecoveryAction.RESTART_SERVICES,
) -> DiagnosisResult:
    """Propose-only diagnosis: CC investigated and PROPOSES an action (never acts)."""
    return DiagnosisResult(
        likely_cause="server process crashed",
        confidence_pct=80,
        evidence=[],
        recommended_action=action,
        reasoning="proposed for approval",
        source="cc",
        outcome="proposed",
        actions_taken=[],
    )


def _seed_state(config: GuardianConfig, **fields) -> Path:
    """Write a minimal state.json so run_check loads it (from_dict fills defaults)."""
    import json

    config.state_path.mkdir(parents=True, exist_ok=True)
    state_path = config.state_path / "state.json"
    state_path.write_text(json.dumps(fields))
    return state_path


def _alert_titles(mock_dispatcher: MagicMock) -> list[str]:
    """Titles of every Alert passed to dispatcher.send (Alert is the positional arg)."""
    return [call.args[0].title for call in mock_dispatcher.send.call_args_list]


class TestBootAwareEpisodeReset:
    """`run_check` must actually CALL the reboot reset, and the "Genesis
    recovered" ping must key on the latch rather than on which rung we came from.

    Both were built-but-unverified-as-wired: deleting the call site left 304
    tests green, and re-adding the `old_state == CONFIRMED_DEAD` gate left 120
    green, because every existing test seeds `current_state="confirmed_dead"`.
    """

    @pytest.mark.asyncio
    async def test_run_check_resets_the_episode_after_a_host_reboot(
        self, config: GuardianConfig,
    ) -> None:
        state_path = _seed_state(
            config,
            current_state="confirmed_dead",
            first_failure_at="2020-01-01T00:00:00+00:00",   # long expired
            recovery_attempts=2,
            boot_id="1a2b3c4d-0000-4111-8000-000000000001",
        )
        mock_dispatcher = MagicMock()
        mock_dispatcher.send = AsyncMock()

        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check._build_dispatcher", return_value=mock_dispatcher),
            patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
            patch("genesis.guardian.check.load_secrets", return_value={}),
            patch(
                "genesis.guardian.check.read_boot_id",
                return_value="9f9f9f9f-0000-4222-8000-000000000002",
            ),
        ):
            await run_check(config)

        import json

        saved = json.loads(state_path.read_text())
        assert saved["boot_id"] == "9f9f9f9f-0000-4222-8000-000000000002"
        assert saved["current_state"] != "confirmed_dead", (
            "the ladder must restart from HEALTHY, not resume mid-climb"
        )
        assert saved["recovery_attempts"] == 2, (
            "the escalation budget must survive — refunding it on every reboot "
            "turns a bounded ladder into an unbounded loop"
        )

    @pytest.mark.asyncio
    async def test_run_check_leaves_state_alone_within_one_boot(
        self, config: GuardianConfig,
    ) -> None:
        state_path = _seed_state(
            config,
            current_state="confirmed_dead",
            down_alert_sent=True,
            first_failure_at=_now_iso(),
            boot_id="1a2b3c4d-0000-4111-8000-000000000001",
        )
        mock_dispatcher = MagicMock()
        mock_dispatcher.send = AsyncMock()

        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check._build_dispatcher", return_value=mock_dispatcher),
            patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
            patch("genesis.guardian.check.load_secrets", return_value={}),
            patch(
                "genesis.guardian.check.read_boot_id",
                return_value="1a2b3c4d-0000-4111-8000-000000000001",
            ),
        ):
            await run_check(config)

        import json

        saved = json.loads(state_path.read_text())
        assert saved["current_state"] == "confirmed_dead", (
            "same boot — an in-flight episode must not be discarded"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "predecessor", ["awaiting_self_heal", "contacting_genesis", "recovered"],
    )
    async def test_restored_ping_fires_from_any_predecessor(
        self, config: GuardianConfig, predecessor: str,
    ) -> None:
        """The latch is the predicate, not the rung. Before this, an episode that
        ended from any state other than CONFIRMED_DEAD left `down_alert_sent`
        stuck True — muting every LATER down-alert, permanently."""
        _seed_state(
            config,
            current_state=predecessor,
            down_alert_sent=True,
            first_failure_at=_now_iso(),
        )
        mock_dispatcher = MagicMock()
        mock_dispatcher.send = AsyncMock()

        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_healthy_snapshot()),
            ),
            patch("genesis.guardian.check._build_dispatcher", return_value=mock_dispatcher),
            patch("genesis.guardian.check._handle_healthy", AsyncMock()),
            patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
            patch("genesis.guardian.check.load_secrets", return_value={}),
        ):
            await run_check(config)

        titles = _alert_titles(mock_dispatcher)
        restored = [t for t in titles if "recovered" in t.lower() or "restored" in t.lower()]
        assert len(restored) == 1, f"expected one close-out ping, got {titles}"

    @pytest.mark.asyncio
    async def test_no_ping_when_no_down_alert_was_sent(
        self, config: GuardianConfig,
    ) -> None:
        """The negative twin — the flag, not the state, is what gates it."""
        _seed_state(config, current_state="recovered", down_alert_sent=False)
        mock_dispatcher = MagicMock()
        mock_dispatcher.send = AsyncMock()

        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_healthy_snapshot()),
            ),
            patch("genesis.guardian.check._build_dispatcher", return_value=mock_dispatcher),
            patch("genesis.guardian.check._handle_healthy", AsyncMock()),
            patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
            patch("genesis.guardian.check.load_secrets", return_value={}),
        ):
            await run_check(config)

        titles = _alert_titles(mock_dispatcher)
        assert not [t for t in titles if "recovered" in t.lower()], titles


class TestGuardianAlertOnce:
    """GUARD-R2-01 — alert once per down-episode + a single 'restored' ping.

    Minimal scope: stop the every-30s storm (re-diagnosis + re-alert) and add the
    currently-missing restored notification for autonomous recovery.
    """

    @pytest.mark.asyncio
    async def test_handle_confirmed_dead_skips_when_down_alert_already_sent(
        self, config: GuardianConfig
    ) -> None:
        """Repeat ticks must NOT re-diagnose or re-alert once the episode was handled."""
        sm = ConfirmationStateMachine(config)
        sm._state.current_state = GuardianState.CONFIRMED_DEAD
        sm._state.down_alert_sent = True

        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        diagnosis_engine = MagicMock()
        diagnosis_engine.diagnose = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        await _handle_confirmed_dead(config, sm, dispatcher, diagnosis_engine, recovery_engine)

        diagnosis_engine.diagnose.assert_not_called()  # no expensive Opus re-run
        dispatcher.send.assert_not_called()  # no re-alert
        recovery_engine.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_leftover_gate2_prompt_is_retired_and_the_episode_reopens(
        self, config: GuardianConfig,
    ) -> None:
        """#5348: a run killed during Gate 2 leaves Gate 1 answered/gone and a
        Gate 2 prompt open with down_alert_sent set. The next run must not
        stay quiet behind live Gate 2 buttons nothing reads: it retires that
        prompt (buttons off, owner told) and starts afresh from Gate 1."""
        sm = ConfirmationStateMachine(config)
        sm._state.current_state = GuardianState.CONFIRMED_DEAD
        sm._state.down_alert_sent = True
        sm._state.first_failure_at = _now_iso()
        sm.record_open_gate(_GATE2_LABEL, 55)

        channel = MagicMock()
        channel.send_text = AsyncMock(return_value=1)
        channel.send_gate = AsyncMock(return_value=77)
        channel.close_gate = AsyncMock()
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        diagnosis_engine = MagicMock()
        diagnosis_engine.diagnose = AsyncMock(return_value=_proposed_diagnosis())
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()
        approve_flow = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch("genesis.guardian.check._execute_recovery_with_approval", approve_flow),
        ):
            await _handle_confirmed_dead(
                config, sm, dispatcher, diagnosis_engine, recovery_engine,
            )

        diagnosis_engine.diagnose.assert_awaited_once()  # fresh diagnosis, not quiet
        approve_flow.assert_awaited_once()  # ...into a fresh Gate 1 flow
        channel.close_gate.assert_awaited_once_with(55)  # leftover buttons off
        texts = [c.args[0] for c in channel.send_text.await_args_list]
        assert any("no longer active" in t and _GATE2_LABEL in t for t in texts)
        assert sm.state.open_gates == {}

    @pytest.mark.asyncio
    async def test_a_kill_between_gates_reopens_the_episode_not_quiet(
        self, config: GuardianConfig,
    ) -> None:
        """#5348: Gate 1 approved and the run killed during the ensuing
        diagnosis leaves down_alert_sent set, no open prompt, and only the
        persisted continuation. The next run must restart the approval flow
        (fresh diagnosis into Gate 1), not stay quiet behind the latch until
        an auto-reset — or forever once the reset budget is spent."""
        sm = ConfirmationStateMachine(config)
        sm._state.current_state = GuardianState.CONFIRMED_DEAD
        sm._state.down_alert_sent = True
        sm._state.first_failure_at = _now_iso()
        sm.mark_gate1_approved_pending()
        assert sm.state.open_gates == {}  # Gate 1's record is already gone

        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        diagnosis_engine = MagicMock()
        diagnosis_engine.diagnose = AsyncMock(return_value=_proposed_diagnosis())
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()
        approve_flow = AsyncMock()

        with (
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch("genesis.guardian.check._execute_recovery_with_approval", approve_flow),
        ):
            await _handle_confirmed_dead(
                config, sm, dispatcher, diagnosis_engine, recovery_engine,
            )

        diagnosis_engine.diagnose.assert_awaited_once()  # resumed, not quiet
        approve_flow.assert_awaited_once()  # ...into a fresh Gate 1 flow

    @pytest.mark.asyncio
    async def test_handle_confirmed_dead_proceeds_and_marks_flag_when_clear(
        self, config: GuardianConfig
    ) -> None:
        """First handling (flag clear) diagnoses, then marks the episode as alerted."""
        sm = ConfirmationStateMachine(config)
        sm._state.current_state = GuardianState.CONFIRMED_DEAD
        sm._state.down_alert_sent = False
        sm._state.first_failure_at = _now_iso()

        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        diagnosis_engine = MagicMock()
        diagnosis_engine.diagnose = AsyncMock(return_value=_cc_unavailable_diagnosis())
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
        ):
            await _handle_confirmed_dead(config, sm, dispatcher, diagnosis_engine, recovery_engine)

        diagnosis_engine.diagnose.assert_awaited_once()
        assert sm.state.down_alert_sent is True  # episode now marked — next tick skips

    @pytest.mark.asyncio
    async def test_autonomous_recovery_sends_one_restored_ping_and_clears_flag(
        self, config: GuardianConfig
    ) -> None:
        """Container returns on its own from CONFIRMED_DEAD → exactly one restored ping."""
        state_path = _seed_state(
            config,
            current_state="confirmed_dead",
            down_alert_sent=True,
            first_failure_at=_now_iso(),
        )
        mock_dispatcher = MagicMock()
        mock_dispatcher.send = AsyncMock()

        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_healthy_snapshot()),
            ),
            patch("genesis.guardian.check._build_dispatcher", return_value=mock_dispatcher),
            patch("genesis.guardian.check._handle_healthy", AsyncMock()),
            patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
            patch("genesis.guardian.check.load_secrets", return_value={}),
        ):
            await run_check(config)

        titles = _alert_titles(mock_dispatcher)
        restored = [t for t in titles if "restored" in t.lower() or "recovered" in t.lower()]
        assert len(restored) == 1, f"expected one restored ping, got titles={titles}"

        import json

        saved = json.loads(state_path.read_text())
        assert saved["current_state"] == "healthy"
        assert saved["down_alert_sent"] is False  # cleared on genuine recovery

    @pytest.mark.asyncio
    async def test_auto_reset_does_not_ping_or_clear_flag(self, config: GuardianConfig) -> None:
        """Auto-reset (still-down) must NOT emit a restored ping nor clear the flag.

        The auto-reset trap: auto-reset routes CONFIRMED_DEAD→HEALTHY while the
        container is STILL down (all_alive=False). A naive 'clear on recovery'
        would wipe the throttle here and re-enable the storm.
        """
        state_path = _seed_state(
            config,
            current_state="confirmed_dead",
            down_alert_sent=True,
            first_failure_at="2026-01-01T00:00:00+00:00",  # long past timeout → auto-reset
            auto_reset_count=0,
        )
        mock_dispatcher = MagicMock()
        mock_dispatcher.send = AsyncMock()

        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check._build_dispatcher", return_value=mock_dispatcher),
            patch("genesis.guardian.check._handle_healthy", AsyncMock()),
            patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
            patch("genesis.guardian.check.load_secrets", return_value={}),
        ):
            await run_check(config)

        titles = _alert_titles(mock_dispatcher)
        assert not any("restored" in t.lower() or "recovered" in t.lower() for t in titles), (
            f"auto-reset must not ping restored; titles={titles}"
        )

        import json

        saved = json.loads(state_path.read_text())
        assert saved["down_alert_sent"] is True  # retained — storm stays suppressed

    @pytest.mark.asyncio
    async def test_storm_suppressed_across_ticks(self, config: GuardianConfig) -> None:
        """Two CONFIRMED_DEAD ticks: alert on the first, silence on the second."""
        _seed_state(
            config,
            current_state="confirmed_dead",
            down_alert_sent=False,
            first_failure_at=_now_iso(),  # recent → no auto-reset
        )
        mock_dispatcher = MagicMock()
        mock_dispatcher.send = AsyncMock()

        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch.object(
                DiagnosisEngine,
                "diagnose",
                AsyncMock(return_value=_cc_unavailable_diagnosis()),
            ),
            patch("genesis.guardian.check._build_dispatcher", return_value=mock_dispatcher),
            patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
            patch("genesis.guardian.check.load_secrets", return_value={}),
        ):
            await run_check(config)  # tick 1 — should alert
            count_after_tick1 = mock_dispatcher.send.call_count
            await run_check(config)  # tick 2 — should stay quiet
            count_after_tick2 = mock_dispatcher.send.call_count

        assert count_after_tick1 >= 1, "first down tick must alert"
        assert count_after_tick2 == count_after_tick1, (
            "second tick must NOT re-alert (storm killed)"
        )

    @pytest.mark.asyncio
    async def test_diagnosis_crash_unmarks_flag_for_retry(self, config: GuardianConfig) -> None:
        """If diagnosis raises before any alert, the flag is un-marked so the
        next tick retries instead of silently muting the episode."""
        sm = ConfirmationStateMachine(config)
        sm._state.current_state = GuardianState.CONFIRMED_DEAD
        sm._state.down_alert_sent = False

        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        diagnosis_engine = MagicMock()
        diagnosis_engine.diagnose = AsyncMock(side_effect=RuntimeError("cc crashed"))
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            pytest.raises(RuntimeError, match="cc crashed"),
        ):
            await _handle_confirmed_dead(config, sm, dispatcher, diagnosis_engine, recovery_engine)

        assert sm.state.down_alert_sent is False  # un-marked → next tick retries

    @pytest.mark.asyncio
    async def test_cc_resolved_is_firewalled_not_auto_confirmed(
        self, config: GuardianConfig
    ) -> None:
        """Propose-only firewall: a CC 'resolved' claim is NOT trusted.

        Under propose-only mode CC must never self-resolve. If it does anyway
        (a regression / stale response), `_handle_cc_resolved` must route to the
        approval gate and never auto-confirm recovery. With no Telegram channel
        (MagicMock dispatcher → empty `_channels`), the gate falls back to a
        manual-intervention alert and does NOT auto-recover: state stays
        CONFIRMED_DEAD and the storm-suppression flag is retained (it clears only
        on genuine recovery — covered by the autonomous-recovery test above)."""
        sm = ConfirmationStateMachine(config)
        sm._state.current_state = GuardianState.CONFIRMED_DEAD
        sm._state.down_alert_sent = True

        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with patch(
            "genesis.guardian.check.collect_all_signals",
            AsyncMock(return_value=_dead_snapshot()),
        ):
            await _handle_cc_resolved(
                config, sm, dispatcher, _resolved_diagnosis(), recovery_engine
            )

        # The untrusted "resolved" claim must NOT trigger auto-recovery...
        recovery_engine.execute.assert_not_called()
        # ...nor flip the system healthy on CC's say-so...
        assert sm.current_state == GuardianState.CONFIRMED_DEAD
        # ...and the episode stays open (storm stays suppressed; clears on real recovery).
        assert sm.state.down_alert_sent is True
        # A manual-intervention alert must have fired (no Telegram approval channel).
        titles = _alert_titles(dispatcher)
        assert any(
            "approval gate unavailable" in t.lower() or "no telegram" in t.lower() for t in titles
        ), f"expected manual-intervention alert; got {titles}"

    @pytest.mark.asyncio
    async def test_full_episode_is_two_pings_regardless_of_duration(
        self, config: GuardianConfig
    ) -> None:
        """Acceptance (user requirement): one 'down' + one 'restored' per episode,
        no matter how many ticks it stays down."""
        _seed_state(
            config,
            current_state="confirmed_dead",
            down_alert_sent=False,
            first_failure_at=_now_iso(),
        )
        mock_dispatcher = MagicMock()
        mock_dispatcher.send = AsyncMock()

        # Three consecutive down ticks (CC unavailable).
        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch.object(
                DiagnosisEngine,
                "diagnose",
                AsyncMock(return_value=_cc_unavailable_diagnosis()),
            ),
            patch("genesis.guardian.check._build_dispatcher", return_value=mock_dispatcher),
            patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
            patch("genesis.guardian.check.load_secrets", return_value={}),
        ):
            await run_check(config)
            down_side_alerts = mock_dispatcher.send.call_count
            await run_check(config)
            await run_check(config)

        # Down-side alert count did NOT grow over the extra ticks.
        assert mock_dispatcher.send.call_count == down_side_alerts
        assert down_side_alerts >= 1

        # Now it recovers on its own.
        with (
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_healthy_snapshot()),
            ),
            patch("genesis.guardian.check._build_dispatcher", return_value=mock_dispatcher),
            patch("genesis.guardian.check._handle_healthy", AsyncMock()),
            patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
            patch("genesis.guardian.check.load_secrets", return_value={}),
        ):
            await run_check(config)

        titles = _alert_titles(mock_dispatcher)
        restored = [t for t in titles if "restored" in t.lower() or "recovered" in t.lower()]
        assert len(restored) == 1, f"expected exactly one restored ping; titles={titles}"


def _mock_gate_channel(poll_returns: object) -> MagicMock:
    """Mock TelegramAlertChannel for the approval gate.

    `send_text` returns a truthy message_id (the poll target is mocked, so the
    exact id is irrelevant); `send_gate`, the prompt with buttons, records into
    the same mock so the messages read in order. `poll_for_keyword` yields
    `poll_returns` — a single str (every gate gets it) or a list (one value
    consumed per gate).
    """
    channel = MagicMock()
    channel.send_text = channel.send_gate = AsyncMock(return_value=1)
    channel.close_gate = AsyncMock()
    if isinstance(poll_returns, (list, tuple)):
        channel.poll_for_keyword = AsyncMock(side_effect=list(poll_returns))
    else:
        channel.poll_for_keyword = AsyncMock(return_value=poll_returns)
    return channel


class TestTwoGateApproval:
    """`_execute_recovery_with_approval` — gate everything: no recovery without an
    APPROVE reply to BOTH gates; self-cancel on genuine recovery; no fixed timeout."""

    def _sm(self, config: GuardianConfig) -> ConfirmationStateMachine:
        sm = ConfirmationStateMachine(config)
        sm._state.current_state = GuardianState.CONFIRMED_DEAD
        sm._state.down_alert_sent = True
        sm._state.first_failure_at = _now_iso()
        return sm

    @pytest.mark.asyncio
    async def test_approve_then_approve_executes(self, config: GuardianConfig) -> None:
        """APPROVE at both gates → the proposed action runs exactly once."""
        sm = self._sm(config)
        channel = _mock_gate_channel(["APPROVE", "APPROVE"])
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch.object(
                DiagnosisEngine, "diagnose", AsyncMock(return_value=_proposed_diagnosis())
            ),
        ):
            await _execute_recovery_with_approval(
                config,
                sm,
                dispatcher,
                recovery_engine,
                _proposed_diagnosis(),
            )

        recovery_engine.execute.assert_awaited_once()
        assert channel.poll_for_keyword.await_count == 2  # one reply per gate
        all_sent = " ".join(str(c.args[0]) for c in channel.send_text.await_args_list)
        assert "explicitly reauthorizes" not in all_sent
        # _execute_recovery_with_approval delegates flag-clearing to the recovery
        # engine (which clears only on VERIFIED recovery). On APPROVE it must NOT
        # clear the flag itself — recovery_engine is mocked here, so it stays set.
        assert sm.state.down_alert_sent is True

    @pytest.mark.asyncio
    async def test_revert_redirected_to_rollback_when_git_unhealthy(
        self,
        config: GuardianConfig,
    ) -> None:
        """F.1: diagnosis proposes REVERT_CODE but container git is unhealthy → the
        PROPOSAL is redirected to SNAPSHOT_ROLLBACK BEFORE Gate 2, so the user
        approves (and the engine executes) the action that actually runs — never a
        silent post-approval action swap."""
        sm = self._sm(config)
        channel = _mock_gate_channel(["APPROVE", "APPROVE"])
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch.object(
                DiagnosisEngine,
                "diagnose",
                AsyncMock(return_value=_proposed_diagnosis(RecoveryAction.REVERT_CODE)),
            ),
            patch(
                "genesis.guardian.git_watch.container_git_supports_revert",
                AsyncMock(return_value=False),
            ),
        ):
            await _execute_recovery_with_approval(
                config,
                sm,
                dispatcher,
                recovery_engine,
                _proposed_diagnosis(RecoveryAction.REVERT_CODE),
            )

        recovery_engine.execute.assert_awaited_once()
        executed = recovery_engine.execute.await_args.args[0]
        assert executed.recommended_action == RecoveryAction.SNAPSHOT_ROLLBACK
        # The Gate-2 approval prompt must name the redirected action, not the revert.
        all_sent = " ".join(str(c.args[0]) for c in channel.send_text.await_args_list)
        assert "SNAPSHOT_ROLLBACK" in all_sent
        assert "REVERT_CODE" not in all_sent
        assert "Approving explicitly reauthorizes those saved peers" in all_sent
        gate2 = next(
            c.args[0] for c in channel.send_text.await_args_list if "Proposed:" in c.args[0]
        )
        assert gate2.index("saved peer permissions") < gate2.index("Tap Approve</b> to execute")

    @pytest.mark.asyncio
    async def test_revert_preserved_when_git_healthy(
        self,
        config: GuardianConfig,
    ) -> None:
        """REVERT_CODE proposal + healthy container git → executed as REVERT_CODE
        (no redirect); the user approves exactly what runs."""
        sm = self._sm(config)
        channel = _mock_gate_channel(["APPROVE", "APPROVE"])
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch.object(
                DiagnosisEngine,
                "diagnose",
                AsyncMock(return_value=_proposed_diagnosis(RecoveryAction.REVERT_CODE)),
            ),
            patch(
                "genesis.guardian.git_watch.container_git_supports_revert",
                AsyncMock(return_value=True),
            ),
            patch(
                "genesis.guardian.recovery.container_on_live",
                AsyncMock(return_value=False),
            ),
        ):
            await _execute_recovery_with_approval(
                config,
                sm,
                dispatcher,
                recovery_engine,
                _proposed_diagnosis(RecoveryAction.REVERT_CODE),
            )

        executed = recovery_engine.execute.await_args.args[0]
        assert executed.recommended_action == RecoveryAction.REVERT_CODE

    @pytest.mark.asyncio
    async def test_revert_redirected_to_container_restart_on_live(
        self,
        config: GuardianConfig,
    ) -> None:
        """#3492 D3: on `live` a revert never runs. The PROPOSAL becomes the
        ladder's next rung, RESTART_CONTAINER, before Gate 2, so the user
        approves what runs; its server start runs the boot repair."""
        sm = self._sm(config)
        channel = _mock_gate_channel(["APPROVE", "APPROVE"])
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch.object(
                DiagnosisEngine,
                "diagnose",
                AsyncMock(return_value=_proposed_diagnosis(RecoveryAction.REVERT_CODE)),
            ),
            patch(
                "genesis.guardian.git_watch.container_git_supports_revert",
                AsyncMock(return_value=True),
            ),
            patch(
                "genesis.guardian.recovery.container_on_live",
                AsyncMock(return_value=True),
            ),
        ):
            await _execute_recovery_with_approval(
                config,
                sm,
                dispatcher,
                recovery_engine,
                _proposed_diagnosis(RecoveryAction.REVERT_CODE),
            )

        executed = recovery_engine.execute.await_args.args[0]
        assert executed.recommended_action == RecoveryAction.RESTART_CONTAINER
        assert "`live`" in executed.likely_cause
        # The probe may only have failed to show otherwise; no heal is claimed.
        assert "or could not be shown not to be" in executed.likely_cause
        assert "deploy_candidates drop" in executed.likely_cause
        assert "runs the boot repair" not in executed.likely_cause

    @pytest.mark.asyncio
    async def test_live_head_without_manifest_is_still_redirected(
        self,
        config: GuardianConfig,
    ) -> None:
        """HEAD on `live` with no deploy manifest: the predicate says `other`,
        but the branch alone keeps the revert from running."""
        sm = self._sm(config)
        channel = _mock_gate_channel(["APPROVE", "APPROVE"])
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        async def container(*args, **kwargs):
            if "symbolic-ref" in args[-1]:
                return (0, "refs/heads/live\n", "")
            return (1, "other\n", "")  # live_checkout.py, no manifest

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch.object(
                DiagnosisEngine,
                "diagnose",
                AsyncMock(return_value=_proposed_diagnosis(RecoveryAction.REVERT_CODE)),
            ),
            patch(
                "genesis.guardian.git_watch.container_git_supports_revert",
                AsyncMock(return_value=True),
            ),
            patch("genesis.guardian.recovery._run_subprocess", container),
        ):
            await _execute_recovery_with_approval(
                config,
                sm,
                dispatcher,
                recovery_engine,
                _proposed_diagnosis(RecoveryAction.REVERT_CODE),
            )

        executed = recovery_engine.execute.await_args.args[0]
        assert executed.recommended_action == RecoveryAction.RESTART_CONTAINER
        gate2 = next(
            c.args[0] for c in channel.send_text.await_args_list if "Proposed:" in c.args[0]
        )
        assert "RESTART_CONTAINER" in gate2
        assert "REVERT_CODE" not in gate2

    @pytest.mark.asyncio
    async def test_deny_at_gate1_does_not_execute(self, config: GuardianConfig) -> None:
        """DENY at Gate 1 → never diagnose, never execute, episode flag cleared."""
        sm = self._sm(config)
        channel = _mock_gate_channel("DENY")
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch.object(DiagnosisEngine, "diagnose", AsyncMock()) as diag,
        ):
            await _execute_recovery_with_approval(
                config,
                sm,
                dispatcher,
                recovery_engine,
                _proposed_diagnosis(),
            )

        recovery_engine.execute.assert_not_called()
        diag.assert_not_called()  # DENY at gate 1 → no diagnosis run
        assert sm.state.down_alert_sent is False  # episode closed → next tick re-diagnoses

    @pytest.mark.asyncio
    async def test_deny_at_gate2_does_not_execute(self, config: GuardianConfig) -> None:
        """APPROVE Gate 1 (diagnose) then DENY Gate 2 → action NOT executed."""
        sm = self._sm(config)
        channel = _mock_gate_channel(["APPROVE", "DENY"])
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch.object(
                DiagnosisEngine, "diagnose", AsyncMock(return_value=_proposed_diagnosis())
            ),
        ):
            await _execute_recovery_with_approval(
                config,
                sm,
                dispatcher,
                recovery_engine,
                _proposed_diagnosis(),
            )

        recovery_engine.execute.assert_not_called()
        assert sm.state.down_alert_sent is False

    @pytest.mark.asyncio
    async def test_self_recovery_stands_down_without_executing(
        self,
        config: GuardianConfig,
    ) -> None:
        """Health returns while waiting at Gate 1 → stand down: no poll, no
        execution, flag cleared (the no-timeout self-cancel)."""
        sm = self._sm(config)
        channel = _mock_gate_channel("APPROVE")  # would approve, but never polled
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_healthy_snapshot()),
            ),
        ):
            await _execute_recovery_with_approval(
                config,
                sm,
                dispatcher,
                recovery_engine,
                _proposed_diagnosis(),
            )

        recovery_engine.execute.assert_not_called()
        channel.poll_for_keyword.assert_not_awaited()  # recovered before reading a reply
        assert sm.state.down_alert_sent is False

    @pytest.mark.asyncio
    async def test_escalate_executes_without_a_gate(self, config: GuardianConfig) -> None:
        """ESCALATE = no safe automated action → execute (manual alert) with NO
        approval gate (nothing to approve)."""
        sm = self._sm(config)
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with patch("genesis.guardian.check._find_telegram_channel") as find:
            await _execute_recovery_with_approval(
                config,
                sm,
                dispatcher,
                recovery_engine,
                _proposed_diagnosis(RecoveryAction.ESCALATE),
            )

        recovery_engine.execute.assert_awaited_once()
        find.assert_not_called()  # ESCALATE short-circuits before the gate

    @pytest.mark.asyncio
    async def test_no_telegram_channel_never_auto_recovers(
        self,
        config: GuardianConfig,
    ) -> None:
        """No Telegram channel → alert for manual action, NEVER auto-recover."""
        sm = self._sm(config)
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=None),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
        ):
            await _execute_recovery_with_approval(
                config,
                sm,
                dispatcher,
                recovery_engine,
                _proposed_diagnosis(),
            )

        recovery_engine.execute.assert_not_called()
        titles = _alert_titles(dispatcher)
        assert any(
            "approval gate unavailable" in t.lower() or "no telegram" in t.lower() for t in titles
        ), f"expected manual-intervention alert; got {titles}"

    @pytest.mark.asyncio
    async def test_gate1_send_failure_clears_flag_for_retry(
        self,
        config: GuardianConfig,
    ) -> None:
        """A failed Gate-1 prompt send must NOT permanently mute the Guardian: a
        failed delivery isn't a successful 'alert once', so the flag is cleared and
        the next cycle retries (recovers from a transient Telegram failure)."""
        sm = self._sm(config)
        channel = MagicMock()
        channel.send_text = channel.send_gate = AsyncMock(return_value=None)  # send fails
        channel.poll_for_keyword = AsyncMock()
        channel.close_gate = AsyncMock()
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
        ):
            await _execute_recovery_with_approval(
                config,
                sm,
                dispatcher,
                recovery_engine,
                _proposed_diagnosis(),
            )

        recovery_engine.execute.assert_not_called()
        channel.poll_for_keyword.assert_not_awaited()  # never reached the poll
        assert sm.state.down_alert_sent is False  # cleared → next cycle retries

    @pytest.mark.asyncio
    async def test_gate2_send_failure_clears_flag_for_retry(
        self,
        config: GuardianConfig,
    ) -> None:
        """APPROVE Gate 1, then the Gate-2 prompt send fails → no execution, and
        the flag is cleared so the next cycle retries instead of going silent."""
        sm = self._sm(config)
        channel = MagicMock()
        # gate1 prompt ok, "Diagnosing…" ok, gate2 prompt FAILS (None)
        channel.send_text = channel.send_gate = AsyncMock(side_effect=[1, 111, None])
        channel.poll_for_keyword = AsyncMock(return_value="APPROVE")
        channel.close_gate = AsyncMock()
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch.object(
                DiagnosisEngine, "diagnose", AsyncMock(return_value=_proposed_diagnosis())
            ),
        ):
            await _execute_recovery_with_approval(
                config,
                sm,
                dispatcher,
                recovery_engine,
                _proposed_diagnosis(),
            )

        recovery_engine.execute.assert_not_called()
        assert sm.state.down_alert_sent is False

    @pytest.mark.asyncio
    async def test_both_gates_carry_buttons_and_lose_them_when_answered(
        self,
        config: GuardianConfig,
    ) -> None:
        """Gate 1 and Gate 2 go out through send_gate (Approve/Deny buttons), and
        each gate's buttons are removed once its wait ends."""
        sm = self._sm(config)
        channel = MagicMock()
        channel.send_text = AsyncMock(return_value=1)
        channel.send_gate = AsyncMock(side_effect=[10, 20])
        channel.close_gate = AsyncMock()
        channel.poll_for_keyword = AsyncMock(side_effect=["APPROVE", "DENY"])
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch.object(
                DiagnosisEngine, "diagnose", AsyncMock(return_value=_proposed_diagnosis())
            ),
        ):
            await _execute_recovery_with_approval(
                config, sm, dispatcher, recovery_engine, _proposed_diagnosis(),
            )

        gate1, gate2 = (c.args[0] for c in channel.send_gate.await_args_list)
        assert "Tap Approve" in gate1 and "Tap Approve" in gate2
        assert not any("Tap Approve" in c.args[0] for c in channel.send_text.await_args_list)
        assert [c.args[0] for c in channel.close_gate.await_args_list] == [10, 20]
        recovery_engine.execute.assert_not_called()  # Gate 2 denied

    @pytest.mark.asyncio
    async def test_a_later_run_accepts_a_reply_to_the_earlier_gate1_prompt(
        self, config: GuardianConfig, tmp_path: Path,
    ) -> None:
        """#5348: a run killed while waiting at Gate 1 leaves its prompt in the
        persisted state; the next run waits on that same message (no fresh
        Gate 1 is sent), so the owner's reply to it is honoured."""
        first = self._sm(config)
        state_file = tmp_path / "state.json"
        first.load_state(state_file)
        first.record_open_gate(_GATE1_LABEL, 42, destination="dest-1")
        assert first.persist()  # what a killed run leaves on disk

        sm = ConfirmationStateMachine(config)  # the next run, a fresh process
        sm.load_state(state_file)
        assert sm.open_gate(_GATE1_LABEL) == 42
        assert sm.open_gate_destination(_GATE1_LABEL) == "dest-1"

        channel = MagicMock()
        channel.gate_destination = "dest-1"  # same chat/bot: re-attach allowed
        channel.send_text = AsyncMock(return_value=1)
        channel.send_gate = AsyncMock(side_effect=[99])  # only Gate 2 may send
        channel.close_gate = AsyncMock()
        channel.poll_for_keyword = AsyncMock(side_effect=["APPROVE", "DENY"])
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch.object(
                DiagnosisEngine, "diagnose", AsyncMock(return_value=_proposed_diagnosis())
            ),
        ):
            await _execute_recovery_with_approval(
                config, sm, dispatcher, recovery_engine, _proposed_diagnosis(),
            )

        # Gate 1 was waited on by its earlier id, and never re-sent.
        assert channel.poll_for_keyword.await_args_list[0].args[0] == (42,)
        assert channel.send_gate.await_count == 1  # Gate 2 only
        assert "Proposed:" in channel.send_gate.await_args_list[0].args[0]
        texts = [c.args[0] for c in channel.send_text.await_args_list]
        assert any("still open" in t for t in texts)  # told it is waited on
        assert 42 in [c.args[0] for c in channel.close_gate.await_args_list]
        recovery_engine.execute.assert_not_called()  # Gate 2 denied

    @pytest.mark.asyncio
    async def test_a_reply_to_a_superseded_gate2_prompt_is_said_no_longer_active(
        self, config: GuardianConfig,
    ) -> None:
        """#5348: a run killed at Gate 2 leaves that prompt open; the next run
        sends a fresh Gate 1 and retires the Gate 2 prompt (buttons off, owner
        told), so its tap/reply can never be read as this run's answer."""
        sm = self._sm(config)
        sm.record_open_gate(_GATE2_LABEL, 55)
        channel = MagicMock()
        channel.send_text = AsyncMock(return_value=1)
        channel.send_gate = AsyncMock(side_effect=[10])
        channel.close_gate = AsyncMock()
        channel.poll_for_keyword = AsyncMock(side_effect=["DENY"])
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
        ):
            await _execute_recovery_with_approval(
                config, sm, dispatcher, recovery_engine, _proposed_diagnosis(),
            )

        assert [c.args[0] for c in channel.close_gate.await_args_list] == [55, 10]
        texts = [c.args[0] for c in channel.send_text.await_args_list]
        assert any("no longer active" in t and _GATE2_LABEL in t for t in texts)
        assert sm.state.open_gates == {}  # DENY concluded the flow
        recovery_engine.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_gate2_is_never_reused_even_when_asked_directly(
        self, config: GuardianConfig,
    ) -> None:
        """#5348: _gate_to_wait(reuse=False) — Gate 2's shape — retires a
        leftover Gate 2 prompt (buttons off, owner told) and sends this
        run's own, so an approval can never name an earlier diagnosis's
        action."""
        sm = self._sm(config)
        sm.record_open_gate(_GATE2_LABEL, 55)
        channel = MagicMock()
        channel.send_text = AsyncMock(return_value=1)
        channel.send_gate = AsyncMock(return_value=77)
        channel.close_gate = AsyncMock()

        msg_id = await _gate_to_wait(
            sm, channel, _GATE2_LABEL, "fresh Gate 2 text", reuse=False,
        )

        assert msg_id == 77
        channel.send_gate.assert_awaited_once_with("fresh Gate 2 text")
        channel.close_gate.assert_awaited_once_with(55)
        texts = [c.args[0] for c in channel.send_text.await_args_list]
        assert any("no longer active" in t for t in texts)
        assert sm.open_gate(_GATE2_LABEL) == 77

    @pytest.mark.asyncio
    async def test_a_gate_prompt_that_cannot_be_persisted_is_closed_not_waited_on(
        self, config: GuardianConfig,
    ) -> None:
        """#5348: the checkpoint after sending a gate prompt fails, so the
        prompt is closed and reported inactive and no wait starts on it —
        the caller takes its delivery-retry path instead."""
        sm = self._sm(config)
        channel = MagicMock()
        channel.send_text = AsyncMock(return_value=1)
        channel.send_gate = AsyncMock(return_value=10)
        channel.close_gate = AsyncMock()

        with patch.object(sm, "persist", return_value=False):
            msg_id = await _gate_to_wait(sm, channel, _GATE1_LABEL, "Gate 1 text")

        assert msg_id is None
        channel.close_gate.assert_awaited_once_with(10)
        texts = [c.args[0] for c in channel.send_text.await_args_list]
        assert any("no longer active" in t for t in texts)
        assert sm.state.open_gates == {}
        assert sm.state.stale_gate_ids == [10]  # a reply to it is answered stale

    @pytest.mark.asyncio
    async def test_a_stale_reply_during_gate2_is_answered_and_the_wait_goes_on(
        self, config: GuardianConfig,
    ) -> None:
        """#5348: an APPROVE typed to the (closed) Gate 1 prompt while Gate 2
        waits is reported stale and said so; only the Gate 2 answer counts."""
        sm = self._sm(config)
        channel = MagicMock()
        channel.send_text = AsyncMock(return_value=1)
        channel.send_gate = AsyncMock(side_effect=[10, 20])
        channel.close_gate = AsyncMock()
        channel.poll_for_keyword = AsyncMock(
            side_effect=["APPROVE", STALE_SENTINEL, "DENY"]
        )
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch.object(
                DiagnosisEngine, "diagnose", AsyncMock(return_value=_proposed_diagnosis())
            ),
        ):
            await _execute_recovery_with_approval(
                config, sm, dispatcher, recovery_engine, _proposed_diagnosis(),
            )

        texts = [c.args[0] for c in channel.send_text.await_args_list]
        assert any("no longer active" in t for t in texts)
        assert channel.poll_for_keyword.await_count == 3
        # The stale poll carried Gate 1's id as stale, Gate 2's as the gate.
        stale_poll = channel.poll_for_keyword.await_args_list[1]
        assert stale_poll.args[0] == (20,) and stale_poll.args[3] == (10,)
        recovery_engine.execute.assert_not_called()  # Gate 2 denied, stale ignored

    @pytest.mark.asyncio
    async def test_gate1_approval_persists_a_continuation_before_the_diagnosis(
        self, config: GuardianConfig, tmp_path: Path,
    ) -> None:
        """#5348: the run is killed during the diagnosis that follows a Gate 1
        APPROVE. The continuation was persisted before Gate 1's record was
        removed, so disk shows down_alert_sent with no open prompt but the
        episode resumable — not the silent latch the next run would sit on."""
        sm = self._sm(config)
        state_file = tmp_path / "state.json"
        sm.load_state(state_file)
        channel = MagicMock()
        channel.send_text = AsyncMock(return_value=1)
        channel.send_gate = AsyncMock(side_effect=[10])  # Gate 1 only
        channel.close_gate = AsyncMock()
        channel.poll_for_keyword = AsyncMock(side_effect=["APPROVE"])
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch.object(
                DiagnosisEngine, "diagnose",
                AsyncMock(side_effect=RuntimeError("killed during diagnosis")),
            ),
            pytest.raises(RuntimeError, match="killed during diagnosis"),
        ):
            await _execute_recovery_with_approval(
                config, sm, dispatcher, recovery_engine, _proposed_diagnosis(),
            )

        assert sm.state.open_gates == {}  # Gate 1 closed when its wait ended
        assert sm.state.gate1_approved_pending is True
        assert sm.state.down_alert_sent is True  # ...the latch a quiet run sits on
        fresh = ConfirmationStateMachine(config)  # what the next run loads
        fresh.load_state(state_file)
        assert fresh.gate1_approval_pending() is True
        assert fresh.state.open_gates == {}
        recovery_engine.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_gate1_prompt_from_another_chat_is_not_reused(
        self, config: GuardianConfig,
    ) -> None:
        """#5348: telegram_chat_id changed while Gate 1 was open. The old
        prompt's id in the new chat may be an unrelated message, so it is
        never waited on (a reply there must not supply the approval) nor
        closed here: a fresh Gate 1 goes out in this chat instead."""
        sm = self._sm(config)
        sm.record_open_gate(_GATE1_LABEL, 42, destination="chat-a")
        channel = MagicMock()
        channel.gate_destination = "chat-b"
        channel.send_text = AsyncMock(return_value=1)
        channel.send_gate = AsyncMock(side_effect=[99])
        channel.close_gate = AsyncMock()
        channel.poll_for_keyword = AsyncMock(side_effect=["DENY"])
        dispatcher = MagicMock()
        dispatcher.send = AsyncMock()
        recovery_engine = MagicMock()
        recovery_engine.execute = AsyncMock()

        with (
            patch("genesis.guardian.check._find_telegram_channel", return_value=channel),
            patch(
                "genesis.guardian.check.collect_all_signals",
                AsyncMock(return_value=_dead_snapshot()),
            ),
        ):
            await _execute_recovery_with_approval(
                config, sm, dispatcher, recovery_engine, _proposed_diagnosis(),
            )

        # Waited on the fresh prompt, never the old id in this chat.
        assert channel.poll_for_keyword.await_args_list[0].args[0] == (99,)
        assert "still open" not in " ".join(
            c.args[0] for c in channel.send_text.await_args_list
        )
        closed = [c.args[0] for c in channel.close_gate.await_args_list]
        assert 42 not in closed and closed == [99]  # only the fresh prompt closed
        assert 42 not in sm.state.stale_gate_ids  # not remembered in this chat
        assert sm.state.open_gates == {}  # DENY concluded the restarted flow
        assert sm.state.gate1_approved_pending is False
        recovery_engine.execute.assert_not_called()


class TestGateWaitUnitTimeout:
    """#5348: the unit's start timeout must not kill a run merely waiting for
    approval. The gate waits are unbounded in code, so the unit disables its
    start timeout; this pins the two against each other."""

    def test_the_unit_allows_the_unbounded_gate_wait(self) -> None:
        unit = (
            Path(__file__).resolve().parents[2] / "config" / "genesis-guardian.service"
        ).read_text()
        timeouts = [
            line.split("=", 1)[1].strip()
            for line in unit.splitlines()
            if line.startswith("TimeoutStartSec=")
        ]
        assert _GATE_WAIT_DEADLINE_S is None  # Gate 1/2: no fixed timeout
        assert timeouts == ["infinity"]


class TestHealthySnapshotWiring:
    """_maintain_snapshots must produce the offline lifeline: a daily healthy
    snapshot, taken ONLY when the guardian state is HEALTHY this tick.

    Before this wiring, mark_healthy() had zero callers — SNAPSHOT_ROLLBACK
    could never succeed because nothing ever created a healthy snapshot.
    """

    def _snapshots_mock(self) -> MagicMock:
        snapshots = MagicMock()
        snapshots.prune = AsyncMock(return_value=0)
        snapshots.enforce_expiry_policy = AsyncMock(return_value=True)
        snapshots.mark_healthy = AsyncMock(
            return_value="guardian-20260703-000000-healthy",
        )
        return snapshots

    @pytest.mark.asyncio
    async def test_takes_healthy_snapshot_when_healthy(
        self,
        config: GuardianConfig,
    ) -> None:
        snapshots = self._snapshots_mock()
        await _maintain_snapshots(config, snapshots, is_healthy=True)
        snapshots.mark_healthy.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_healthy_snapshot_when_not_healthy(
        self,
        config: GuardianConfig,
    ) -> None:
        """NEVER snapshot a broken container as 'healthy'."""
        snapshots = self._snapshots_mock()
        await _maintain_snapshots(config, snapshots, is_healthy=False)
        snapshots.mark_healthy.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_healthy_snapshot_when_disabled(
        self,
        config: GuardianConfig,
    ) -> None:
        config.snapshots.healthy_enabled = False
        snapshots = self._snapshots_mock()
        await _maintain_snapshots(config, snapshots, is_healthy=True)
        snapshots.mark_healthy.assert_not_called()

    @pytest.mark.asyncio
    async def test_healthy_snapshot_respects_daily_marker(
        self,
        config: GuardianConfig,
    ) -> None:
        from datetime import UTC, datetime

        marker = config.state_path / ".last_prune"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(datetime.now(UTC).isoformat())

        snapshots = self._snapshots_mock()
        await _maintain_snapshots(config, snapshots, is_healthy=True)
        snapshots.mark_healthy.assert_not_called()

    @pytest.mark.asyncio
    async def test_mark_healthy_failure_does_not_stop_marker(
        self,
        config: GuardianConfig,
    ) -> None:
        """A failing healthy-take must not wedge the daily cadence."""
        snapshots = self._snapshots_mock()
        snapshots.mark_healthy = AsyncMock(side_effect=RuntimeError("incus down"))
        await _maintain_snapshots(config, snapshots, is_healthy=True)
        assert (config.state_path / ".last_prune").exists()


class TestPoolReliefWiring:
    """Relief runs every tick BEFORE the cycle; a refused lifeline refresh is
    loud (throttled) and retried within the hour on its OWN marker, so the
    daily prune/expiry stay daily."""

    def _snapshots(self, name=None, refusal="pool_gate", note=None):
        snapshots = MagicMock()
        snapshots.prune = AsyncMock(return_value=0)
        snapshots.enforce_expiry_policy = AsyncMock(return_value=True)
        snapshots.mark_healthy = AsyncMock(return_value=name)
        snapshots.last_refusal = None if name else refusal
        snapshots.last_rotation_note = note
        return snapshots

    @pytest.mark.asyncio
    async def test_relief_runs_before_the_cycle(self, config: GuardianConfig) -> None:
        order: list[str] = []

        async def relief(*a, **k):
            order.append("relief")

        async def cycle(*a, **k):
            order.append("cycle")

        with (
            patch("genesis.guardian.check._check_pool_relief", relief),
            patch("genesis.guardian.check._check_cycle", cycle),
            patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
            patch("genesis.guardian.check.load_secrets", return_value={}),
        ):
            await run_check(config)
        assert order == ["relief", "cycle", "relief"]  # pre-probe, cycle, post-probe

    @pytest.mark.asyncio
    async def test_delete_first_reserves_relief_settle(self, config: GuardianConfig) -> None:
        """The settle runs both ways, and is persisted BEFORE mark_healthy may
        delete: the callback it is handed stamps relief's last_action."""
        from genesis.guardian.pool_relief import delete_first_allowed

        snapshots = self._snapshots(name="guardian-20260101-000000-healthy")
        await _maintain_snapshots(config, snapshots, is_healthy=True, dispatcher=AsyncMock())
        kwargs = snapshots.mark_healthy.await_args.kwargs
        assert kwargs["delete_first_allowed"] is True
        assert delete_first_allowed(config)  # nothing stamped until the callback runs
        assert kwargs["reserve_settle"]() is True
        assert not delete_first_allowed(config)  # now relief is settling

    @pytest.mark.parametrize("value", ["false", "no", 1])
    @pytest.mark.asyncio
    async def test_non_bool_healthy_enabled_takes_nothing(
        self, config: GuardianConfig, value,
    ) -> None:
        """The loader does not coerce: `healthy_enabled: "false"` is a truthy
        string, and must not take (or delete-first) a healthy snapshot."""
        config.snapshots.healthy_enabled = value
        snapshots = self._snapshots(name="guardian-20260101-000000-healthy")
        await _maintain_snapshots(config, snapshots, is_healthy=True, dispatcher=AsyncMock())
        snapshots.mark_healthy.assert_not_called()

    @pytest.mark.asyncio
    async def test_relief_frees_rollback_snapshots_only_after_the_probe(
        self, config: GuardianConfig,
    ) -> None:
        """The pre-cycle pass never frees rollback snapshots (the probe has not
        run); the post-cycle pass may, only when THIS tick's probe said
        HEALTHY."""
        for post_state, expect in ((GuardianState.HEALTHY, True), (GuardianState.CONFIRMED_DEAD, False)):
            seen: list = []
            sm = MagicMock()
            sm.current_state = GuardianState.HEALTHY  # the STALE pre-probe state
            sm.state.signal_history = []

            async def relief(
                *a, healthy_confirmed=False, alert_when_deferred=True, _seen=seen, **k,
            ):
                _seen.append((healthy_confirmed, alert_when_deferred))

            async def cycle(*a, _sm=sm, _post=post_state, **k):
                # The probe's verdict, recorded the way process() records it.
                from datetime import UTC, datetime

                _sm.current_state = _post
                _sm.state.signal_history = [{
                    "at": datetime.now(UTC).isoformat(),
                    "all_alive": _post == GuardianState.HEALTHY,
                }]

            with (
                patch("genesis.guardian.check._check_pool_relief", relief),
                patch("genesis.guardian.check._check_cycle", cycle),
                patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
                patch("genesis.guardian.check.load_secrets", return_value={}),
                patch("genesis.guardian.check.ConfirmationStateMachine", return_value=sm),
                patch("genesis.guardian.check._maintain_snapshots", AsyncMock()),
            ):
                await run_check(config)
            assert seen == [(False, False), (expect, True)], post_state

    @pytest.mark.asyncio
    async def test_unwritable_cadence_marker_skips_rotation(self, config: GuardianConfig) -> None:
        snapshots = self._snapshots(name="guardian-20260101-000000-healthy")
        with patch("genesis.guardian.check._touch_marker", return_value=False):
            await _maintain_snapshots(config, snapshots, is_healthy=True, dispatcher=AsyncMock())
        snapshots.mark_healthy.assert_not_called()

    @pytest.mark.asyncio
    async def test_unconfirmed_delete_note_is_throttled(self, config: GuardianConfig) -> None:
        """A timed-out delete-first (nothing confirmed deleted) says so, but
        through the refusal throttle — not on every hourly retry."""
        from datetime import UTC, datetime, timedelta

        dispatcher = AsyncMock()
        calls = 0
        for _ in range(3):
            snapshots = self._snapshots(note="deleting the lifeline did not confirm")
            snapshots.last_rotation_deleted = False
            # Make every iteration genuinely due (an absent marker would fall
            # back to .last_prune, which the first pass stamps).
            config.state_path.mkdir(parents=True, exist_ok=True)
            (config.state_path / ".last_healthy").write_text(
                (datetime.now(UTC) - timedelta(days=2)).isoformat(),
            )
            await _maintain_snapshots(config, snapshots, is_healthy=True, dispatcher=dispatcher)
            calls += snapshots.mark_healthy.await_count
        assert calls == 3  # guard-the-guard: every pass really ran the refresh
        assert dispatcher.send.await_count == 1

    @pytest.mark.asyncio
    async def test_missing_lifeline_is_refreshed_early(self, config: GuardianConfig) -> None:
        """Audit: relief deleted the lifeline; a replacement should not wait for
        the daily cadence — but a pool that keeps refusing is retried at most
        hourly, never every tick."""
        from datetime import UTC, datetime, timedelta

        config.state_path.mkdir(parents=True, exist_ok=True)
        marker = config.state_path / ".last_healthy"
        (config.state_path / ".last_prune").write_text(datetime.now(UTC).isoformat())
        for age_h, has_lifeline, expect in (
            (2, False, True),    # no lifeline, last try 2h ago -> due now
            (2, True, False),    # lifeline present -> daily cadence
            (0.2, False, False), # no lifeline but tried 12 min ago -> wait
        ):
            marker.write_text((datetime.now(UTC) - timedelta(hours=age_h)).isoformat())
            snapshots = self._snapshots(name="guardian-20260101-000000-healthy")
            snapshots.get_latest_healthy = AsyncMock(
                return_value="guardian-20260101-000000-healthy" if has_lifeline else None,
            )
            await _maintain_snapshots(config, snapshots, is_healthy=True, dispatcher=AsyncMock())
            assert (snapshots.mark_healthy.await_count == 1) is expect, (age_h, has_lifeline)

    @pytest.mark.asyncio
    async def test_relief_crash_alerts_once_a_day(self, config: GuardianConfig) -> None:
        from genesis.guardian.check import _check_pool_relief

        dispatcher = AsyncMock()
        with patch(
            "genesis.guardian.pool_relief.check_pool_relief",
            AsyncMock(side_effect=ValueError("bad config")),
        ):
            await _check_pool_relief(config, dispatcher, MagicMock())
            await _check_pool_relief(config, dispatcher, MagicMock())
        assert dispatcher.send.await_count == 1
        assert "failing" in dispatcher.send.await_args.args[0].title

    @pytest.mark.asyncio
    async def test_relief_crash_alert_needs_a_persisted_throttle(
        self, config: GuardianConfig,
    ) -> None:
        """Unwritable state dir: the daily throttle cannot stick, so the
        alert must not be sent at all (else every 30s tick)."""
        from genesis.guardian.check import _check_pool_relief

        dispatcher = AsyncMock()
        with (
            patch(
                "genesis.guardian.pool_relief.check_pool_relief",
                AsyncMock(side_effect=ValueError("bad config")),
            ),
            patch("genesis.guardian.check._touch_marker", return_value=False),
        ):
            for _ in range(3):
                await _check_pool_relief(config, dispatcher, MagicMock())
        dispatcher.send.assert_not_called()

    @pytest.mark.asyncio
    async def test_refused_refresh_alerts_and_retries_in_an_hour(
        self, config: GuardianConfig,
    ) -> None:
        from datetime import UTC, datetime

        snapshots = self._snapshots(refusal="pool_space")
        dispatcher = AsyncMock()
        await _maintain_snapshots(config, snapshots, is_healthy=True, dispatcher=dispatcher)
        dispatcher.send.assert_awaited_once()
        alert = dispatcher.send.await_args.args[0]
        assert "NOT refreshed" in alert.title and "pool_space" in alert.body
        stamp = datetime.fromisoformat((config.state_path / ".last_healthy").read_text())
        hours_since = (datetime.now(UTC) - stamp).total_seconds() / 3600
        assert 22.9 < hours_since < 23.1  # the healthy cadence reopens in ~1h

    @pytest.mark.asyncio
    async def test_hourly_retry_does_not_rerun_the_daily_prune(
        self, config: GuardianConfig,
    ) -> None:
        """Review: sharing one marker re-ran expiry + prune every hour while
        the pool refused. The retry now reopens only the healthy snapshot."""
        from datetime import UTC, datetime, timedelta

        snapshots = self._snapshots()
        await _maintain_snapshots(config, snapshots, is_healthy=True, dispatcher=AsyncMock())
        # an hour later the healthy retry is due again; the prune is not
        marker = config.state_path / ".last_healthy"
        marker.write_text((datetime.now(UTC) - timedelta(hours=25)).isoformat())
        await _maintain_snapshots(config, snapshots, is_healthy=True, dispatcher=AsyncMock())
        assert snapshots.mark_healthy.await_count == 2
        assert snapshots.prune.await_count == 1

    @pytest.mark.asyncio
    async def test_refusal_alert_is_throttled_not_hourly(self, config: GuardianConfig) -> None:
        snapshots = self._snapshots()
        dispatcher = AsyncMock()
        await _maintain_snapshots(config, snapshots, is_healthy=True, dispatcher=dispatcher)
        # an hour later: the retry marker (stamped now - 23h) is due again
        from datetime import UTC, datetime, timedelta

        (config.state_path / ".last_healthy").write_text(
            (datetime.now(UTC) - timedelta(hours=24, minutes=1)).isoformat()
        )
        await _maintain_snapshots(config, snapshots, is_healthy=True, dispatcher=dispatcher)
        assert snapshots.mark_healthy.await_count == 2
        assert dispatcher.send.await_count == 1

    @pytest.mark.asyncio
    async def test_rotation_passes_the_relief_permission(self, config: GuardianConfig) -> None:
        snapshots = self._snapshots(name="guardian-20260101-000000-healthy")
        with patch(
            "genesis.guardian.pool_relief.delete_first_allowed", return_value=False,
        ):
            await _maintain_snapshots(config, snapshots, is_healthy=True, dispatcher=AsyncMock())
        assert snapshots.mark_healthy.await_args.kwargs["delete_first_allowed"] is False

    @pytest.mark.asyncio
    async def test_delete_first_rotation_is_reported(self, config: GuardianConfig) -> None:
        snapshots = self._snapshots(
            name="guardian-20260101-000000-healthy",
            note="pool refused the create (pool_space); deleted ...",
        )
        snapshots.last_rotation_deleted = True
        dispatcher = AsyncMock()
        await _maintain_snapshots(config, snapshots, is_healthy=True, dispatcher=dispatcher)
        assert "delete-first" in dispatcher.send.await_args.args[0].title

    @pytest.mark.asyncio
    async def test_plain_rotation_is_silent(self, config: GuardianConfig) -> None:
        snapshots = self._snapshots(name="guardian-20260101-000000-healthy")
        dispatcher = AsyncMock()
        await _maintain_snapshots(config, snapshots, is_healthy=True, dispatcher=dispatcher)
        dispatcher.send.assert_not_called()


class TestProbeConfirmedHealthy:
    """Internal review, BLOCKER: the state machine reaches HEALTHY with every
    signal down (auto-reset out of CONFIRMED_DEAD). Rollback snapshots — relief's
    post-cycle pass and the daily healthy refresh — must follow THIS tick's
    probe, never the state. Real state machine, real run_check."""

    @staticmethod
    async def _run(config, snapshot) -> list:
        calls: list = []

        async def relief(*a, healthy_confirmed=False, **k):
            calls.append(("relief", healthy_confirmed))

        async def maintain(*a, is_healthy=False, **k):
            calls.append(("maintain", is_healthy))

        with (
            patch("genesis.guardian.check.collect_all_signals", AsyncMock(return_value=snapshot)),
            patch("genesis.guardian.check._build_dispatcher", return_value=MagicMock(send=AsyncMock())),
            patch("genesis.guardian.check._handle_healthy", AsyncMock()),
            patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
            patch("genesis.guardian.check.load_secrets", return_value={}),
            patch("genesis.guardian.check._check_pool_relief", relief),
            patch("genesis.guardian.check._maintain_snapshots", maintain),
        ):
            await run_check(config)
        return calls

    @pytest.mark.asyncio
    async def test_auto_reset_while_down_confirms_nothing(self, config: GuardianConfig) -> None:
        import json

        state_path = _seed_state(
            config,
            current_state="confirmed_dead",
            first_failure_at="2026-01-01T00:00:00+00:00",  # long past → auto-reset
            auto_reset_count=0,
        )
        calls = await self._run(config, _dead_snapshot())
        # guard-the-guard: the auto-reset really landed on HEALTHY
        assert json.loads(state_path.read_text())["current_state"] == "healthy"
        assert calls == [("relief", False), ("relief", False), ("maintain", False)]

    @pytest.mark.asyncio
    async def test_a_healthy_probe_confirms(self, config: GuardianConfig) -> None:
        calls = await self._run(config, _healthy_snapshot())
        assert calls == [("relief", False), ("relief", True), ("maintain", True)]

    def test_a_stale_probe_confirms_nothing(self) -> None:
        from datetime import UTC, datetime, timedelta

        from genesis.guardian.check import _probe_confirmed_healthy

        now = datetime.now(UTC)
        sm = MagicMock()
        sm.current_state = GuardianState.HEALTHY
        sm.state.signal_history = [{"at": (now - timedelta(minutes=5)).isoformat(), "all_alive": True}]
        assert _probe_confirmed_healthy(sm, now) is False  # an EARLIER tick's probe
        sm.state.signal_history = [{"at": now.isoformat(), "all_alive": True}]
        assert _probe_confirmed_healthy(sm, now) is True
        sm.state.signal_history = [{"at": now.isoformat(), "all_alive": False}]
        assert _probe_confirmed_healthy(sm, now) is False
        sm.state.signal_history = []
        assert _probe_confirmed_healthy(sm, now) is False


def test_guardian_log_stamps_carry_their_utc_offset():
    import logging
    import re
    import time

    from genesis.guardian.check import _setup_logging

    # The datefmt _setup_logging actually configures (the file handler uses the
    # same value), not the constant, so a reverted call site fails here.
    with patch("logging.basicConfig") as basic:
        _setup_logging()
    datefmt = basic.call_args.kwargs["datefmt"]
    record = logging.LogRecord("guardian", logging.INFO, __file__, 1, "x", None, None)
    stamp = logging.Formatter("%(asctime)s", datefmt=datefmt).format(record)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4}", stamp)
    assert stamp.endswith(time.strftime("%z", time.localtime(record.created)))


class TestCCCanaryWiring:
    """run_check runs the recovery-brain auth canary only on a tick whose probe
    found Genesis healthy (during an outage the diagnosis takes that path)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("healthy", [True, False])
    async def test_canary_runs_only_on_a_healthy_probe(self, config: GuardianConfig, healthy: bool) -> None:
        config.cc.enabled = False  # no real diagnosis run; the canary itself is mocked below
        _seed_state(config, current_state="confirmed_dead", first_failure_at="2020-01-01T00:00:00+00:00")
        mock_dispatcher = MagicMock()
        mock_dispatcher.send = AsyncMock()
        canary = AsyncMock()
        with (
            patch("genesis.guardian.check.collect_all_signals", AsyncMock(return_value=_dead_snapshot())),
            patch("genesis.guardian.check._build_dispatcher", return_value=mock_dispatcher),
            patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
            patch("genesis.guardian.check.load_secrets", return_value={}),
            patch("genesis.guardian.check._probe_confirmed_healthy", return_value=healthy),
            patch("genesis.guardian.cc_canary.maybe_run_cc_canary", canary),
        ):
            await run_check(config)
        assert canary.await_count == (1 if healthy else 0)

    @pytest.mark.asyncio
    async def test_canary_runs_after_the_snapshot_and_every_check(self, config: GuardianConfig) -> None:
        # Its call can take minutes: it must not delay a check, nor widen the gap
        # between the probe and the healthy snapshot that probe authorises.
        config.cc.enabled = False
        _seed_state(config, current_state="confirmed_dead", first_failure_at="2020-01-01T00:00:00+00:00")
        mock_dispatcher = MagicMock()
        mock_dispatcher.send = AsyncMock()
        order: list[str] = []

        def _rec(name):
            return AsyncMock(side_effect=lambda *a, **k: order.append(name))

        with (
            patch("genesis.guardian.check.collect_all_signals", AsyncMock(return_value=_dead_snapshot())),
            patch("genesis.guardian.check._build_dispatcher", return_value=mock_dispatcher),
            patch("genesis.guardian.check._write_guardian_heartbeat", AsyncMock()),
            patch("genesis.guardian.check.load_secrets", return_value={}),
            patch("genesis.guardian.check._probe_confirmed_healthy", return_value=True),
            patch("genesis.guardian.check._maintain_snapshots", _rec("snapshots")),
            patch("genesis.guardian.check._check_repo_bundle_and_alert", _rec("last_check")),
            patch("genesis.guardian.cc_canary.maybe_run_cc_canary", _rec("canary")),
        ):
            await run_check(config)
        assert order == ["snapshots", "last_check", "canary"]
