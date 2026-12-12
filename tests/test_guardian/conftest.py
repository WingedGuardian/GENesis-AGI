"""Shared fixtures for Guardian tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from genesis.guardian.config import GuardianConfig


@pytest.fixture(autouse=True)
def _deletion_window_any(monkeypatch):
    """Guardian suites written before the deletion window characterize the
    ``any`` behaviour (delete when due), which is exactly main's behaviour
    before the window existed — and without this they would depend on the
    wall clock and on the runner's own timezone config. Window tests
    (test_deletion_window.py) delete this override and set the window
    explicitly."""
    monkeypatch.setenv("GUARDIAN_DELETION_WINDOW", "any")


@pytest.fixture(autouse=True)
def _no_incus_holder(monkeypatch):
    """live_drop.hold starts `incus exec` into the container; no test runs
    incus. Its client here is a local holder that takes no lock (update.lock
    reads free to the hold); test_live_drop_hold.py drives the real resolver."""
    from genesis.guardian import live_drop

    async def _local(*_args, **kw):
        return await asyncio.create_subprocess_exec(
            "sh", "-c", "echo GENESIS_HOLD; exec head -c 1 >/dev/null", **kw
        )

    monkeypatch.setattr(live_drop, "_spawn", _local, raising=False)


@pytest.fixture(autouse=True)
def _reread_still_fails(monkeypatch):
    """The last-moment check reads its failed probes again (#5182); suites that
    hand it a snapshot read Genesis as still down and not paused, and no test
    runs a real probe or pause read. Tests of the re-read set them back."""
    from genesis.guardian import check

    async def _same(_config, snapshot):
        return snapshot

    async def _not_paused(_config):
        from genesis.guardian.health_signals import PauseState

        return PauseState(paused=False)

    monkeypatch.setattr(check, "reread_failed", _same)
    monkeypatch.setattr(check, "check_pause_state", _not_paused)  # its stand-down re-check


@pytest.fixture(autouse=True)
def _cc_canary_stubbed(request, monkeypatch):
    """run_check runs the recovery-brain auth canary on a healthy tick, and the
    canary makes one real `claude -p` call. Suites that drive run_check are not
    about the canary, so its one real call is stubbed to success here.
    test_cc_canary.py exercises the real call path against a stub binary and
    opts out."""
    if request.module.__name__.endswith("test_cc_canary"):
        yield
        return

    from genesis.guardian import cc_canary

    async def _ok(_config, _engine):
        # (status, reason, binary): no binary resolved, as when cc.path is absent.
        return "ok", "ok (stubbed by tests/test_guardian/conftest.py)", None

    # run_check swallows canary exceptions, so a stub that no longer fits
    # _run_once's contract would fail quietly. Record what each run saved
    # and check it after the test instead.
    real_maybe_run = cc_canary.maybe_run_cc_canary
    saved: list[object] = []

    async def _recording(config, *args, **kwargs):
        try:
            await real_maybe_run(config, *args, **kwargs)
        finally:
            path = config.state_path / cc_canary._STATE_FILE
            if path.exists():
                saved.append(json.loads(path.read_text()).get("status"))

    monkeypatch.setattr(cc_canary, "_run_once", _ok)
    monkeypatch.setattr(cc_canary, "maybe_run_cc_canary", _recording)
    yield
    assert all(status == "ok" for status in saved), f"stubbed canary saved {saved}"


@pytest.fixture
def guardian_config() -> GuardianConfig:
    """Default Guardian config for testing."""
    return GuardianConfig()


@pytest.fixture
def config_yaml(tmp_path: Path) -> Path:
    """Write a test guardian.yaml and return its path."""
    yaml_content = """
container_name: test-genesis
container_ip: "10.0.0.1"
health_api_port: 5555
check_interval_s: 15

probes:
  probe_timeout_s: 5
  ping_count: 2

confirmation:
  recheck_delay_s: 10
  max_recheck_attempts: 2
  required_failed_signals: 1

cc:
  enabled: false
  model: haiku

snapshots:
  retention: 3
"""
    p = tmp_path / "guardian.yaml"
    p.write_text(yaml_content)
    return p


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    """Temp directory for state files."""
    d = tmp_path / "guardian-state"
    d.mkdir()
    return d
