"""Every bootstrap step must have a verifiable postcondition (issue #1782).

Before this guard, 11 of the bootstrap steps had no ``_INIT_CHECKS`` entry,
so ``_run_init_step`` recorded ``"ok"`` whenever no exception escaped the
init function -- including when the init function swallowed its own failure
or returned early because an optional dependency was absent. The bootstrap
manifest and ``capabilities.json`` therefore published those subsystems as
ok/active unconditionally.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from freezegun import freeze_time

from genesis.runtime import GenesisRuntime
from genesis.runtime.init import alert_drain, cred_integrity, infra_profile, secrets


def _bootstrap_step_names() -> list[str]:
    """Step names as passed to ``_run_init_step``/``_run_init_step_async``."""
    core = (
        Path(__file__).resolve().parents[2]
        / "src/genesis/runtime/_core.py"
    ).read_text()
    bootstrap = core.split("async def bootstrap(")[1].split("async def stop_outbound_senders")[0]
    return re.findall(r'_run_init_step(?:_async)?\(\s*"([^"]+)"', bootstrap)


class TestInitChecksCoverage:
    def test_every_bootstrap_step_has_a_checked_attribute(self):
        steps = _bootstrap_step_names()
        assert steps, "no bootstrap steps parsed -- source layout changed?"
        missing = [s for s in steps if s not in GenesisRuntime._INIT_CHECKS]
        assert missing == []
        # An explicit None entry has the same unconditional-"ok" effect as a
        # missing one, so no entry may map to None.
        unchecked = [s for s in steps if not GenesisRuntime._INIT_CHECKS.get(s)]
        assert unchecked == []

    @pytest.mark.asyncio
    async def test_noop_step_records_degraded_not_ok(self):
        """A step whose init sets nothing must not record "ok".

        This is the exact failure mode of #1782: most init modules catch
        their own exceptions, so 'ran without raising' is not evidence the
        subsystem came up. On a fresh runtime every checked attribute is
        None, so every step must land on "degraded".
        """
        rt = GenesisRuntime()
        for name in _bootstrap_step_names():
            rt._run_init_step(name, lambda: None)
            assert rt._bootstrap_manifest[name] == "degraded", name

        async def _noop() -> None:
            return None

        for name in _bootstrap_step_names():
            await rt._run_init_step_async(name, _noop)
            assert rt._bootstrap_manifest[name] == "degraded", name

    def test_checked_attributes_start_as_none(self):
        rt = GenesisRuntime()
        for step, attr in GenesisRuntime._INIT_CHECKS.items():
            if attr:
                assert getattr(rt, attr, None) is None, (step, attr)
        for step, attr in GenesisRuntime._INIT_DISABLED_CHECKS.items():
            assert getattr(rt, attr, None) is None, (step, attr)


class TestWireMarkers:
    def test_alert_drain_wire_sets_marker_only_with_loop(self):
        rt = GenesisRuntime()
        alert_drain.wire(rt)  # no awareness loop -> degraded, not wired
        assert rt._alert_drain_wired is None

        rt._awareness_loop = MagicMock()
        alert_drain.wire(rt)
        assert rt._alert_drain_wired is True
        rt._awareness_loop.set_alert_queue_drainer.assert_called_once()

    def test_cred_integrity_wire_sets_marker_only_with_loop(self):
        rt = GenesisRuntime()
        cred_integrity.wire(rt)
        assert rt._cred_integrity_wired is None

        rt._awareness_loop = MagicMock()
        cred_integrity.wire(rt)
        assert rt._cred_integrity_wired is True
        rt._awareness_loop.set_cred_integrity_fn.assert_called_once()

    def test_cred_startup_marker_requires_both_legs(self):
        rt = GenesisRuntime()
        with (
            patch.object(cred_integrity, "check_and_selfheal"),
            patch("genesis.cc.invoker.reconcile_gh_seal"),
        ):
            cred_integrity.selfheal_startup(rt)
        assert rt._cred_integrity_startup_ok is True

        rt2 = GenesisRuntime()
        with (
            patch.object(
                cred_integrity,
                "check_and_selfheal",
                side_effect=RuntimeError("heal failed"),
            ),
            patch("genesis.cc.invoker.reconcile_gh_seal"),
        ):
            cred_integrity.selfheal_startup(rt2)  # still must not raise
        assert rt2._cred_integrity_startup_ok is None

    def test_secrets_marker_only_when_file_loaded(self, tmp_path, monkeypatch):
        rt = GenesisRuntime()
        missing = tmp_path / "nope.env"
        monkeypatch.setattr("genesis.env.secrets_path", lambda: missing)
        with patch("genesis.guardian.alert.queue.enqueue_alert"):
            secrets.load(rt)
        assert rt._secrets_loaded is None

        present = tmp_path / ".env"
        present.write_text("GENESIS_TEST_SECRET=1\n")
        monkeypatch.setattr("genesis.env.secrets_path", lambda: present)
        secrets.load(rt)
        assert rt._secrets_loaded is True


class TestGuardianProbeMarker:
    _FIXED_NOW = "2026-06-15T12:00:00Z"

    def _write_heartbeat(self, tmp_path, **kw) -> None:
        hb = tmp_path / ".genesis" / "guardian_heartbeat.json"
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.write_text(json.dumps(kw))

    def test_fresh_heartbeat_sets_marker(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        with freeze_time(self._FIXED_NOW):
            self._write_heartbeat(tmp_path, timestamp=datetime.now(UTC).isoformat())
            rt = GenesisRuntime()
            rt._probe_guardian_status()
            rt._record_init_outcome("guardian")
        assert rt._guardian_heartbeat_fresh is True
        assert rt._bootstrap_manifest["guardian"] == "ok"
        assert "guardian" not in rt._bootstrap_reasons

    def test_gateway_pause_standdown_records_ok(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        with freeze_time(self._FIXED_NOW):
            self._write_heartbeat(
                tmp_path,
                timestamp=(datetime.now(UTC) - timedelta(seconds=30)).isoformat(),
                standdown="gateway_pause",
            )
            rt = GenesisRuntime()
            rt._probe_guardian_status()
            rt._record_init_outcome("guardian")
        assert rt._guardian_heartbeat_fresh is True
        assert rt._bootstrap_manifest["guardian"] == "ok"
        assert "guardian" not in rt._bootstrap_reasons

    def test_stale_heartbeat_leaves_marker_unset(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        with freeze_time(self._FIXED_NOW):
            stale = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
            self._write_heartbeat(tmp_path, timestamp=stale)
            rt = GenesisRuntime()
            rt._probe_guardian_status()
            rt._record_init_outcome("guardian")
        assert rt._guardian_heartbeat_fresh is None
        assert rt._bootstrap_manifest["guardian"] == "degraded"
        assert "guardian" not in rt._bootstrap_reasons

    def test_reprobe_clears_previous_guardian_reason(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        rt = GenesisRuntime()
        with freeze_time(self._FIXED_NOW):
            rt._probe_guardian_status()
            assert rt._bootstrap_reasons["guardian"] == "no Guardian configured"
            stale = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
            self._write_heartbeat(tmp_path, timestamp=stale)
            rt._probe_guardian_status()
        assert rt._guardian_heartbeat_fresh is None
        assert "guardian" not in rt._bootstrap_reasons

    def test_missing_heartbeat_leaves_marker_unset(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        rt = GenesisRuntime()
        rt._probe_guardian_status()
        assert rt._guardian_heartbeat_fresh is None

    def test_standdown_heartbeat_records_degraded_with_reason(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        with freeze_time(self._FIXED_NOW):
            self._write_heartbeat(
                tmp_path,
                timestamp=datetime.now(UTC).isoformat(),
                standdown="maintenance",
            )
            rt = GenesisRuntime()
            rt._probe_guardian_status()
            rt._record_init_outcome("guardian")
        assert rt._guardian_heartbeat_fresh is None
        assert rt._bootstrap_manifest["guardian"] == "degraded"
        assert rt._bootstrap_reasons["guardian"] == "Guardian standing down (maintenance)"

    def test_configured_but_missing_heartbeat_records_degraded_with_reason(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        cfg = tmp_path / ".genesis" / "guardian_remote.yaml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("host: guardian.example\n")
        rt = GenesisRuntime()
        rt._probe_guardian_status()
        rt._record_init_outcome("guardian")
        assert rt._guardian_heartbeat_fresh is None
        assert rt._bootstrap_manifest["guardian"] == "degraded"
        assert rt._bootstrap_reasons["guardian"] == "Guardian configured but no heartbeat yet"

    def test_missing_heartbeat_records_degraded_with_reason(self, tmp_path, monkeypatch):
        """Missing Guardian heartbeat records 'degraded' with reason 'no Guardian configured'."""
        import os
        import subprocess
        import sys

        from genesis.runtime._capabilities import write_capabilities_file

        monkeypatch.setenv("HOME", str(tmp_path))
        rt = GenesisRuntime()
        rt._probe_guardian_status()
        rt._record_init_outcome("guardian")
        assert rt._bootstrap_manifest["guardian"] == "degraded"
        assert rt._bootstrap_reasons["guardian"] == "no Guardian configured"

        write_capabilities_file(rt)
        cap_doc = json.loads((tmp_path / ".genesis" / "capabilities.json").read_text())
        assert cap_doc["guardian"]["status"] == "degraded"
        assert cap_doc["guardian"]["reason"] == "no Guardian configured"

        manifest_doc = json.loads(
            (tmp_path / ".genesis" / "bootstrap_manifest.json").read_text()
        )
        assert manifest_doc["manifest"]["guardian"] == "degraded"
        assert manifest_doc["reasons"]["guardian"] == "no Guardian configured"

        # Verify scripts/lib/manifest_delta.py carries the reason on regression.
        before_doc = json.dumps({"pid": 1000, "manifest": {"guardian": "ok"}})
        env = {
            **os.environ,
            "HOME": str(tmp_path),
            "SERVER_PID": str(manifest_doc["pid"]),
            "SERVER_PID_BEFORE": "1000",
            "MANIFEST_BEFORE": before_doc,
        }
        res = subprocess.run(
            [sys.executable, "scripts/lib/manifest_delta.py"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert res.stdout.strip() == "guardian (no Guardian configured)"


@pytest.mark.asyncio
async def test_infra_profile_marker_set_after_scheduling():
    rt = GenesisRuntime()

    def fake_tracked_task(coro, *, name=""):
        coro.close()
        return MagicMock()

    with patch("genesis.util.tasks.tracked_task", fake_tracked_task):
        await infra_profile.init_infra_profile(rt)
    assert rt._infra_profile_scheduled is True


@pytest.mark.asyncio
async def test_async_noop_records_degraded_for_newly_checked_steps():
    # Spot-check the steps whose init sets a pre-existing runtime object
    # rather than a completion marker (covered exhaustively above for the
    # sync runner; here the async runner on a representative subset).
    rt = GenesisRuntime()

    async def _noop() -> None:
        return None

    for name in ("direct_session", "ego", "tasks", "reflex", "sentinel", "guardian_monitoring"):
        await rt._run_init_step_async(name, _noop)
        assert rt._bootstrap_manifest[name] == "degraded", name
    # asyncio import kept for parity with callers that await the helper.
    assert asyncio.iscoroutinefunction(_noop)


class TestDeliberateDisableRecording:
    """A step deliberately off in config records "disabled", not "degraded".

    Review on this PR (PRRT_kwDORtO6ds7DcvDx): reflex ships
    ``ingest_enabled: false``, so recording "degraded" made the deploy
    manifest comparison (scripts/lib/manifest_delta.py, where "disabled"
    ranks equal to "ok") report a regression on a healthy restart after
    the upgrade that first records it.
    """

    @pytest.mark.asyncio
    async def test_disabled_marker_records_disabled_async(self):
        rt = GenesisRuntime()
        rt._reflex_disabled = True

        async def _noop() -> None:
            return None

        await rt._run_init_step_async("reflex", _noop)
        assert rt._bootstrap_manifest["reflex"] == "disabled"

    def test_disabled_marker_records_disabled_sync(self):
        rt = GenesisRuntime()
        rt._ego_disabled = True
        rt._run_init_step("ego", lambda: None)
        assert rt._bootstrap_manifest["ego"] == "disabled"

    @pytest.mark.asyncio
    async def test_success_attr_wins_over_disabled_marker(self):
        rt = GenesisRuntime()
        rt._reflex_ingestor = object()
        rt._reflex_disabled = True

        async def _noop() -> None:
            return None

        await rt._run_init_step_async("reflex", _noop)
        assert rt._bootstrap_manifest["reflex"] == "ok"

    @pytest.mark.asyncio
    async def test_raising_step_records_failed_despite_marker(self):
        rt = GenesisRuntime()
        rt._reflex_disabled = True

        async def _boom() -> None:
            raise RuntimeError("boom")

        await rt._run_init_step_async("reflex", _boom)
        assert rt._bootstrap_manifest["reflex"] == "failed: boom"

    @pytest.mark.asyncio
    async def test_reflex_ingest_off_records_disabled_through_runner(self):
        from genesis.reflex.config import ReflexConfig
        from genesis.runtime.init import reflex as reflex_init

        rt = GenesisRuntime()
        rt._db = MagicMock()
        rt._event_bus = MagicMock()
        with patch(
            "genesis.reflex.config.load_reflex_config",
            return_value=ReflexConfig(ingest_enabled=False),
        ):
            await rt._run_init_step_async("reflex", lambda: reflex_init.init(rt))
        assert rt._reflex_disabled is True
        assert rt._reflex_ingestor is None
        assert rt._bootstrap_manifest["reflex"] == "disabled"

    @pytest.mark.asyncio
    async def test_reflex_missing_prereq_stays_degraded(self):
        from genesis.reflex.config import ReflexConfig
        from genesis.runtime.init import reflex as reflex_init

        rt = GenesisRuntime()  # _db/_event_bus still None
        with patch(
            "genesis.reflex.config.load_reflex_config",
            return_value=ReflexConfig(ingest_enabled=True),
        ):
            await rt._run_init_step_async("reflex", lambda: reflex_init.init(rt))
        assert rt._reflex_disabled is None
        assert rt._bootstrap_manifest["reflex"] == "degraded"

    @pytest.mark.asyncio
    async def test_ego_config_off_records_disabled_through_runner(self):
        from types import SimpleNamespace

        from genesis.runtime.init import ego as ego_init

        rt = GenesisRuntime()
        rt._db = MagicMock()
        rt._router = MagicMock()
        rt._cc_invoker = MagicMock()
        rt._session_manager = MagicMock()
        with patch(
            "genesis.ego.config.load_ego_config",
            return_value=SimpleNamespace(enabled=False),
        ):
            await rt._run_init_step_async("ego", lambda: ego_init.init(rt))
        assert rt._ego_disabled is True
        assert rt._bootstrap_manifest["ego"] == "disabled"

    @pytest.mark.asyncio
    async def test_guardian_monitoring_unconfigured_records_disabled(self, tmp_path):
        from genesis.runtime.init.guardian import init_guardian_monitoring

        rt = GenesisRuntime()
        with patch("genesis.runtime.init.guardian.Path.home", return_value=tmp_path):
            await rt._run_init_step_async(
                "guardian_monitoring", lambda: init_guardian_monitoring(rt)
            )
        assert rt._guardian_monitoring_disabled is True
        assert rt._bootstrap_manifest["guardian_monitoring"] == "disabled"
