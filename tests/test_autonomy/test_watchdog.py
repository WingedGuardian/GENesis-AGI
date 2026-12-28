"""Tests for genesis.autonomy.watchdog — health checks and restart decisions."""

from __future__ import annotations

import json
import subprocess
import time
import urllib.error  # noqa: F401 - used by the _liveness_probe_refused fixture
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from genesis.autonomy.types import WatchdogAction
from genesis.autonomy.watchdog import (
    WatchdogChecker,
    get_container_memory,
    reclaim_page_cache,
)

# The real enqueue, captured before the autouse _no_real_alert_queue stubs it,
# for a test that needs the queue's own dedupe (always under a tmp root).
from genesis.guardian.alert.queue import enqueue_alert as _REAL_ENQUEUE_ALERT

# Captured at import time, BEFORE the autouse fixture stubs the class attribute,
# so TestServiceUptimeProbe can drive the real body.
_REAL_SERVICE_UPTIME_S = WatchdogChecker._service_uptime_s


@pytest.fixture(autouse=True)
def _mock_bridge_active():
    """Mock _is_bridge_active so tests don't hit real systemd.

    Returns None (unknown) by default — tests that need specific values
    override this.
    """
    with patch.object(WatchdogChecker, "_is_bridge_active", return_value=None):
        yield


@pytest.fixture(autouse=True)
def _unit_not_starting():
    """systemd is not starting the target (no real systemctl in tests); the
    T-W tests below drive the real probe."""
    with patch.object(WatchdogChecker, "_unit_starting", return_value=None):
        yield


_REAL_STARTUP_PROGRESS = WatchdogChecker._startup_progress


@pytest.fixture(autouse=True)
def _no_startup_progress():
    """No boot is reporting progress (the real record of a live server on a dev
    box must never steer these tests); TestStartupProgress drives the real one."""
    with patch.object(WatchdogChecker, "_startup_progress", return_value=None):
        yield


@pytest.fixture(autouse=True)
def _no_deploy_in_progress():
    """Default every watchdog test to 'no deploy running' so the restart gate is
    deterministic regardless of a real ~/.genesis/update_state.json on the host.
    The IR-2 deploy-guard tests override this to True.
    """
    with patch("genesis.autonomy.watchdog.update_in_progress", return_value=False):
        yield


@pytest.fixture(autouse=True)
def _no_live_service_uptime(monkeypatch):
    """Default the bootstrap-grace probe to 'unknown' so tests are insulated
    from the REAL target unit's uptime on a dev box running genesis-server
    (same pattern as _is_bridge_active above). None falls through to the
    pre-grace restart path; the grace tests patch their own readings.
    """
    monkeypatch.setattr(WatchdogChecker, "_service_uptime_s", lambda self: None)


@pytest.fixture(autouse=True)
def _liveness_probe_refused():
    """Default the off-loop liveness probe to 'connection refused' (verdict
    'down') so every existing restart test is insulated from a live localhost:5000
    — the same insulation pattern as the autouse _is_bridge_active /
    update_in_progress mocks. 'down' falls through to the normal restart path, i.e.
    exactly the pre-feature behavior. The liveness-distinguisher tests below
    override the opener per-scenario to exercise the other verdicts. (The probe
    uses a proxy-free build_opener().open(), so the seam is OpenerDirector.open,
    not urlopen.)
    """

    def _refused(*_a, **_k):
        raise urllib.error.URLError(ConnectionRefusedError("refused"))

    with patch("urllib.request.OpenerDirector.open", side_effect=_refused):
        yield


@pytest.fixture(autouse=True)
def _no_real_alert_queue():
    """Insulate the REAL alert queue: _alert_flap/_alert_starved enqueue to a
    hardcoded ~/.genesis/alerts/queue, so any test reaching them unpatched
    writes a production alert that the live server drains to the owner's
    Telegram (this happened — test-generated 'flap-damping' alerts with
    test-sized backoff values were delivered as if they were real incidents).
    Both call sites import enqueue_alert at call time, so patching the source
    module attribute intercepts them; per-test `patch(...)` layers on top for
    call assertions.
    """
    with patch("genesis.guardian.alert.queue.enqueue_alert", return_value=True):
        yield


@pytest.fixture()
def fresh_status(tmp_path: Path) -> Path:
    """Write a fresh status.json and return the path."""
    status_file = tmp_path / "status.json"
    status_file.write_text(json.dumps({
        "timestamp": datetime.now(UTC).isoformat(),
        "resilience_state": {"cloud": "NORMAL", "memory": "NORMAL"},
        "human_summary": "All systems normal.",
    }))
    return status_file


@pytest.fixture()
def stale_status(tmp_path: Path) -> Path:
    """Write a stale status.json (20 minutes old — exceeds 900s prod threshold)."""
    status_file = tmp_path / "status.json"
    old_time = datetime.now(UTC) - timedelta(minutes=20)
    status_file.write_text(json.dumps({
        "timestamp": old_time.isoformat(),
        "resilience_state": {"cloud": "NORMAL"},
        "human_summary": "All systems normal.",
    }))
    return status_file


@pytest.fixture()
def valid_secrets(tmp_path: Path) -> Path:
    secrets = tmp_path / "secrets.env"
    secrets.write_text("TELEGRAM_BOT_TOKEN=12345:ABC\nGOOGLE_API_KEY=xyz\n")
    return secrets


def _make_checker(
    tmp_path: Path, status_file: Path, secrets_path: Path | None = None, **kwargs
) -> WatchdogChecker:
    return WatchdogChecker(
        status_file=str(status_file),
        staleness_threshold_s=kwargs.get("staleness_threshold_s", 300),
        max_restart_attempts=kwargs.get("max_restart_attempts", 5),
        backoff_initial_s=kwargs.get("backoff_initial_s", 1),
        backoff_max_s=kwargs.get("backoff_max_s", 10),
        config_validation=kwargs.get("config_validation", False),
        secrets_path=str(secrets_path or tmp_path / "secrets.env"),
        state_file=str(tmp_path / "watchdog_state.json"),
        stabilization_s=kwargs.get("stabilization_s", 600),
        flap_window_s=kwargs.get("flap_window_s", 21600),
        flap_threshold=kwargs.get("flap_threshold", 3),
        flap_backoff_max_s=kwargs.get("flap_backoff_max_s", 7200),
    )


class TestDeployInProgress:
    """IR-2: the watchdog must DEFER restarts while a deploy is running.

    A mid-deploy revival takes the DB write lock and deadlocks bootstrap's
    procedure seed. update.sh stops genesis-server on purpose during the
    merge/bootstrap/migrate window; the guard keeps it down until the deploy ends.
    """

    def test_stale_status_defers_when_deploy_in_progress(
        self, tmp_path: Path, stale_status: Path
    ):
        # A stale status normally RESTARTs (see TestStale); during a deploy → SKIP.
        checker = _make_checker(tmp_path, stale_status)
        with patch("genesis.autonomy.watchdog.update_in_progress", return_value=True):
            assert checker.check() is WatchdogAction.SKIP

    def test_deploy_guard_does_not_trip_failure_counter(
        self, tmp_path: Path, stale_status: Path
    ):
        # SKIP returns BEFORE _record_failure, so the backoff / max-restart
        # counter is never burned during a deploy window.
        checker = _make_checker(tmp_path, stale_status)
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps({
            "consecutive_failures": 2, "next_attempt_after": None, "last_reason": "x",
        }))
        with patch("genesis.autonomy.watchdog.update_in_progress", return_value=True):
            checker.check()
        state = json.loads(state_file.read_text())
        assert state["consecutive_failures"] == 2  # unchanged — guard skipped the failure path

    def test_restarts_normally_when_no_deploy(
        self, tmp_path: Path, stale_status: Path
    ):
        # Sanity: with the (default) no-deploy state, stale still RESTARTs — the
        # guard adds zero behavior change outside a deploy window.
        checker = _make_checker(tmp_path, stale_status)
        assert checker.check() is WatchdogAction.RESTART


class TestDatabaseQuarantine:
    def test_quarantine_suppresses_legacy_bridge_restart_without_failure_accounting(
        self, tmp_path: Path, stale_status: Path
    ):
        checker = _make_checker(tmp_path, stale_status)
        state = {
            "consecutive_failures": 2,
            "next_attempt_after": None,
            "last_reason": "target_inactive",
        }

        with (
            patch.object(checker, "_targets_server", return_value=False),
            patch("genesis.autonomy.watchdog.database_is_quarantined", return_value=True),
        ):
            action = checker._restart_if_allowed(state, reason="target_inactive")

        assert action is WatchdogAction.SKIP
        assert state["consecutive_failures"] == 2


@pytest.mark.parametrize("error", [OSError("loop"), RuntimeError("loop")])
def test_a_quarantine_check_that_raises_counts_as_quarantined(error):
    """A symlink loop raises OSError on Python 3.13+ and RuntimeError on 3.12."""
    checker = WatchdogChecker()
    state = {"consecutive_failures": 2, "next_attempt_after": None, "last_reason": "target_inactive"}
    with (
        patch.object(checker, "_targets_server", return_value=False),
        patch("genesis.autonomy.watchdog.database_is_quarantined", side_effect=error),
    ):
        assert checker._restart_if_allowed(state, reason="target_inactive") is WatchdogAction.SKIP
    assert state["consecutive_failures"] == 2


class TestStaleBootstrapGrace:
    """A status file stale from BEFORE the service started is not evidence about
    THIS process (2026-09-08 incident: post-outage boot left a 22,583s-stale
    status.json; the watchdog fired 49s into a ~2min bootstrap and SIGKILLed a
    healthy server — once per boot, twice that day). Service start is treated as
    the freshness epoch: while the unit's own uptime is below the staleness
    threshold, the file cannot yet be expected fresh → SKIP. A genuinely wedged
    server still restarts once its uptime exceeds the threshold, so the grace
    cannot livelock; a failed probe suppresses nothing (pre-existing behavior).
    """

    def test_young_service_grace_skips_restart(
        self, tmp_path: Path, stale_status: Path
    ):
        # The incident shape: stale file, service 49s old (< 300s threshold).
        checker = _make_checker(tmp_path, stale_status)
        with patch.object(WatchdogChecker, "_service_uptime_s", return_value=49.0):
            assert checker.check() is WatchdogAction.SKIP

    def test_grace_does_not_trip_failure_counter(
        self, tmp_path: Path, stale_status: Path
    ):
        # SKIP returns BEFORE _restart_if_allowed, so backoff/flap counters
        # never burn during bootstrap (same contract as the deploy guard).
        checker = _make_checker(tmp_path, stale_status)
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps({
            "consecutive_failures": 2, "next_attempt_after": None, "last_reason": "x",
        }))
        with patch.object(WatchdogChecker, "_service_uptime_s", return_value=49.0):
            checker.check()
        state = json.loads(state_file.read_text())
        assert state["consecutive_failures"] == 2

    def test_old_service_still_restarts(self, tmp_path: Path, stale_status: Path):
        # Control (anti-livelock): a service up longer than the threshold with a
        # still-stale file is genuinely wedged — grace must not suppress that.
        checker = _make_checker(tmp_path, stale_status)
        with patch.object(WatchdogChecker, "_service_uptime_s", return_value=301.0):
            assert checker.check() is WatchdogAction.RESTART

    def test_unknown_uptime_falls_through_to_restart(
        self, tmp_path: Path, stale_status: Path
    ):
        # Probe failure (unit absent, no systemd) preserves pre-grace behavior:
        # suppression requires a POSITIVE young reading.
        checker = _make_checker(tmp_path, stale_status)
        with patch.object(WatchdogChecker, "_service_uptime_s", return_value=None):
            assert checker.check() is WatchdogAction.RESTART

    def test_unpersisted_counter_grants_no_grace(
        self, tmp_path: Path, stale_status: Path
    ):
        # A grace whose counter did not persist is unbounded on a box with a
        # failing state write — each oneshot invocation would reload the old
        # count and re-grant the same slot forever (Codex P2, PR #1858). Deny
        # the skip and fall through to the pre-existing restart path.
        checker = _make_checker(tmp_path, stale_status)
        with (
            patch.object(WatchdogChecker, "_service_uptime_s", return_value=49.0),
            patch.object(WatchdogChecker, "_save_state", return_value=False),
        ):
            assert checker.check() is WatchdogAction.RESTART

    def test_grace_is_bounded_by_skip_counter(
        self, tmp_path: Path, stale_status: Path
    ):
        # ActiveEnter resets on every activation, so a crash-loop that stays
        # `active` at tick time presents a young uptime FOREVER. The explicit
        # counter is what keeps that from renewing the grace indefinitely:
        # max skips, then normal stale-restart handling resumes.
        checker = _make_checker(tmp_path, stale_status)
        with patch.object(WatchdogChecker, "_service_uptime_s", return_value=49.0):
            for _ in range(4):  # default max_bootstrap_grace_skips
                assert checker.check() is WatchdogAction.SKIP
            assert checker.check() is WatchdogAction.RESTART

    def test_grace_counter_clears_on_fresh_status(
        self, tmp_path: Path, stale_status: Path
    ):
        # A genuinely fresh status file (bootstrap finished) resets the whole
        # state including the grace counter, so the NEXT outage gets a full
        # grace budget rather than inheriting spent skips.
        checker = _make_checker(tmp_path, stale_status)
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps({"bootstrap_grace_skips": 3}))
        stale_status.write_text(json.dumps({
            "timestamp": datetime.now(UTC).isoformat(),
            "resilience_state": {"cloud": "NORMAL"},
            "human_summary": "All systems normal.",
        }))
        assert checker.check() is WatchdogAction.SKIP  # healthy
        state = json.loads(state_file.read_text())
        assert state.get("bootstrap_grace_skips", 0) == 0


class TestZombieFileFromPreviousActivation:
    """The zombie branch runs on a status file that is FRESH by timestamp, but a
    restart landing inside the freshness window leaves the PREVIOUS process's
    file in place: its `uptime_s` is that process's (status_writer stamps it from
    the writing runtime's own `_bootstrap_completed_at`) and its scheduler
    heartbeats describe a runtime that no longer exists. So the pre-existing
    `uptime_s < stabilization_s` guard cannot fire, and the first tick after boot
    would restart a healthy, still-bootstrapping server — the same defect the
    stale branch's grace closes, reached through the fresh/zombie path instead
    (Codex P2, PR #1858). The discriminator is systemd's own clock: a status file
    OLDER than the unit's uptime was written before this activation.
    """

    def _retained_zombie(self, tmp_path: Path, *, age_s: float) -> Path:
        """A status.json `age_s` old (inside the freshness window) whose
        heartbeats are 30 min stale and whose uptime_s is far past
        stabilization — i.e. reaches the zombie-restart decision on every
        pre-existing guard."""
        written = datetime.now(UTC) - timedelta(seconds=age_s)
        stale_hb = datetime.now(UTC) - timedelta(minutes=30)
        status_file = tmp_path / "status.json"
        status_file.write_text(json.dumps({
            "timestamp": written.isoformat(),
            "uptime_s": 99999,  # the PREVIOUS process's uptime
            "scheduler_heartbeats": {"surplus": stale_hb.isoformat()},
        }))
        return status_file

    def test_path_assertions_hold(self, tmp_path: Path):
        """Guard against a vacuous fixture: prove this status really does reach
        the zombie decision (fresh by timestamp, zombie heartbeats, past
        stabilization) before the tests below claim the grace is what stopped
        the restart."""
        status = self._retained_zombie(tmp_path, age_s=100)
        checker = _make_checker(tmp_path, status)
        data = json.loads(status.read_text())
        staleness = WatchdogChecker._compute_staleness(data)
        assert staleness is not None and staleness <= checker._staleness_threshold
        assert WatchdogChecker._check_scheduler_heartbeats(data)  # zombie
        assert data["uptime_s"] >= checker._stabilization_s  # stabilization guard cannot fire
        # ...and with no systemd reading at all it restarts (the defect).
        assert checker.check() is WatchdogAction.RESTART

    def test_retained_file_predating_activation_grants_grace(self, tmp_path: Path):
        status = self._retained_zombie(tmp_path, age_s=100)
        checker = _make_checker(tmp_path, status)
        # Unit came up 40s ago; the file is 100s old ⇒ written before this boot.
        with patch.object(WatchdogChecker, "_service_uptime_s", return_value=40.0):
            assert checker.check() is WatchdogAction.SKIP
        # Prove the BOOTSTRAP GRACE is what suppressed it (not some other skip):
        # the shared counter was consumed.
        state = json.loads((tmp_path / "watchdog_state.json").read_text())
        assert state["bootstrap_grace_skips"] == 1

    def test_file_written_by_current_activation_still_restarts(self, tmp_path: Path):
        # Control: unit up 500s, file only 100s old ⇒ THIS process wrote it, so
        # its dead heartbeats are real. Grace must not suppress that.
        status = self._retained_zombie(tmp_path, age_s=100)
        checker = _make_checker(tmp_path, status)
        with patch.object(WatchdogChecker, "_service_uptime_s", return_value=500.0):
            assert checker.check() is WatchdogAction.RESTART
        state = json.loads((tmp_path / "watchdog_state.json").read_text())
        assert state.get("bootstrap_grace_skips", 0) == 0

    def test_zombie_grace_shares_the_bootstrap_bound(self, tmp_path: Path):
        # One counter for both branches: a crash loop must not get a fresh
        # budget per branch. Four skips, then normal zombie-restart handling.
        status = self._retained_zombie(tmp_path, age_s=100)
        checker = _make_checker(tmp_path, status)
        with patch.object(WatchdogChecker, "_service_uptime_s", return_value=40.0):
            for _ in range(4):  # default max_bootstrap_grace_skips
                assert checker.check() is WatchdogAction.SKIP
            assert checker.check() is WatchdogAction.RESTART

    def test_zombie_grace_requires_persisted_counter(self, tmp_path: Path):
        status = self._retained_zombie(tmp_path, age_s=100)
        checker = _make_checker(tmp_path, status)
        with (
            patch.object(WatchdogChecker, "_service_uptime_s", return_value=40.0),
            patch.object(WatchdogChecker, "_save_state", return_value=False),
        ):
            assert checker.check() is WatchdogAction.RESTART


class TestStateCounterSanitization:
    """A persisted counter is arithmetic input (`_coerce_counter(x) + 1`,
    `x += 1`), so a malformed value in watchdog_state.json — null, a string, a
    container, a bool, a negative — must not take the oneshot down with
    TypeError/ValueError/KeyError on every check (Codex P2, PR #1858).
    Normalised at the ONE load boundary so no individual reader has to remember.
    """

    @pytest.mark.parametrize(
        "bad", [None, "3", {}, [], True, False, -5, 2.7, float("nan")],
    )
    def test_malformed_grace_counter_does_not_crash_the_check(
        self, tmp_path: Path, stale_status: Path, bad
    ):
        checker = _make_checker(tmp_path, stale_status)
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps(
            {"consecutive_failures": 0, "bootstrap_grace_skips": bad},
            allow_nan=True,
        ))
        with patch.object(WatchdogChecker, "_service_uptime_s", return_value=49.0):
            assert checker.check() is WatchdogAction.SKIP
        # 2.7 truncates to 2 → 3; everything else normalises to 0 → 1.
        expected = 3 if bad == 2.7 else 1
        assert json.loads(state_file.read_text())["bootstrap_grace_skips"] == expected

    @pytest.mark.parametrize("bad", [None, "9", {}, True, -1])
    def test_malformed_starved_counter_does_not_crash_the_check(
        self, tmp_path: Path, stale_status: Path, bad
    ):
        # Same hazard on the other bounded suppression, reached via the
        # liveness gate inside _restart_if_allowed.
        checker = _liveness_checker(tmp_path, stale_status)
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps({"consecutive_failures": 0, "starved_skips": bad}))
        with patch.object(
            WatchdogChecker, "_probe_liveness",
            return_value=("starved", {"lag_ms": 5000, "sample_age_s": 1}),
        ):
            assert checker.check() is WatchdogAction.SKIP
        assert json.loads(state_file.read_text())["starved_skips"] == 1

    @pytest.mark.parametrize("blob", ["[1, 2]", '"nope"', "5", "null"])
    def test_non_object_state_falls_back_to_defaults(
        self, tmp_path: Path, stale_status: Path, blob: str
    ):
        # Valid JSON that is not an object has no `.get`; every normaliser and
        # reader below would raise AttributeError.
        checker = _make_checker(tmp_path, stale_status)
        (tmp_path / "watchdog_state.json").write_text(blob)
        state = checker._load_state()
        assert state["consecutive_failures"] == 0
        assert state["restart_history"] == []
        assert checker.check() is WatchdogAction.RESTART

    def test_directly_subscripted_keys_are_materialised(
        self, tmp_path: Path, stale_status: Path
    ):
        # Three readers subscript state directly rather than .get() —
        # watchdog.py:561 and :568-569 in _restart_if_allowed, :883 in
        # _record_failure — so a state file that merely OMITS these keys raises
        # KeyError instead of returning an action. (Found by this test: the
        # first draft normalised only consecutive_failures and the check died
        # on `state["next_attempt_after"]`.)
        checker = _make_checker(tmp_path, stale_status)
        (tmp_path / "watchdog_state.json").write_text(json.dumps({"last_reason": "x"}))
        state = checker._load_state()
        assert state["consecutive_failures"] == 0
        assert state["next_attempt_after"] is None
        assert checker.check() is WatchdogAction.RESTART

    @pytest.mark.parametrize("bad", ["soon", {}, [], True, float("inf")])
    def test_malformed_backoff_deadline_does_not_crash_the_check(
        self, tmp_path: Path, stale_status: Path, bad
    ):
        # `time.time() < state["next_attempt_after"]` raises TypeError on a
        # string or a container. None is the field's own "unset" value, so the
        # backoff simply does not apply and the next decision rewrites it.
        checker = _make_checker(tmp_path, stale_status)
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps(
            {"consecutive_failures": 0, "next_attempt_after": bad}, allow_nan=True,
        ))
        assert checker.check() is WatchdogAction.RESTART


class TestServiceUptimeProbe:
    """Drive the REAL _service_uptime_s body (the autouse fixture stubs it for
    every other test, so nothing else runs the subprocess triage). `systemctl
    show <nonexistent> --value` exits 0 with "0" (measured), so `int(raw) == 0`
    — not the returncode — rejects a never-activated unit. BOTH clocks are
    injected below: a HOST-derived stamp went negative <42s after kernel boot.
    """

    def _real_uptime(self, checker: WatchdogChecker) -> float | None:
        return _REAL_SERVICE_UPTIME_S(checker)

    def test_parses_monotonic_active_enter(self, tmp_path: Path, stale_status: Path, monkeypatch):
        checker = _make_checker(tmp_path, stale_status)
        monkeypatch.setattr(time, "clock_gettime", lambda _clock: 10_000.0)
        fake = MagicMock(returncode=0, stdout=f"{int((10_000.0 - 42.0) * 1e6)}\n")
        with patch("genesis.autonomy.watchdog.subprocess.run", return_value=fake):
            uptime = self._real_uptime(checker)
        assert uptime is not None and 41.0 < uptime < 43.0

    @pytest.mark.parametrize(
        "stdout", ["0\n", "", "  \n", "not-a-number", "[not set]", "-5", "²"],
    )
    def test_unparsable_or_never_activated_is_none(
        self, tmp_path: Path, stale_status: Path, stdout: str
    ):
        checker = _make_checker(tmp_path, stale_status)
        fake = MagicMock(returncode=0, stdout=stdout)
        with patch("genesis.autonomy.watchdog.subprocess.run", return_value=fake):
            assert self._real_uptime(checker) is None

    def test_subprocess_failure_is_none(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(tmp_path, stale_status)
        with patch(
            "genesis.autonomy.watchdog.subprocess.run",
            side_effect=subprocess.TimeoutExpired("systemctl", 5),
        ):
            assert self._real_uptime(checker) is None


class TestFlapDamping:
    """Slow recurring same-reason restarts (spaced beyond the stabilization
    window, so consecutive_failures keeps resetting) must eventually back off and
    surface a warning, instead of restarting forever (2026-07 outage: 25x/12h)."""

    def _seed(self, count, reason="zombie_scheduler", age_s=5):
        now = time.time()
        return {
            "consecutive_failures": 0,
            "next_attempt_after": None,
            "restart_history": [{"ts": now - age_s, "reason": reason} for _ in range(count)],
        }

    def test_backs_off_after_threshold(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(tmp_path, stale_status, flap_threshold=3, backoff_max_s=10)
        assert (
            checker._restart_if_allowed(self._seed(3), reason="zombie_scheduler")
            is WatchdogAction.BACKOFF
        )

    def test_below_threshold_still_restarts(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(tmp_path, stale_status, flap_threshold=3, backoff_max_s=10)
        assert (
            checker._restart_if_allowed(self._seed(2), reason="zombie_scheduler")
            is WatchdogAction.RESTART
        )

    def test_reason_damps_against_its_own_history(
        self, tmp_path: Path, stale_status: Path,
    ):
        """The go-forward case, and the one a rename can silently break: a reason
        must match the history it is itself writing."""
        checker = _make_checker(tmp_path, stale_status, flap_threshold=3, backoff_max_s=10)
        assert (
            checker._restart_if_allowed(
                self._seed(3, reason="target_inactive"), reason="target_inactive",
            )
            is WatchdogAction.BACKOFF
        )

    def test_unrelated_reasons_still_do_not_cross_count(
        self, tmp_path: Path, stale_status: Path,
    ):
        checker = _make_checker(tmp_path, stale_status, flap_threshold=3, backoff_max_s=10)
        assert (
            checker._restart_if_allowed(
                self._seed(3, reason="zombie_scheduler"), reason="target_inactive",
            )
            is WatchdogAction.RESTART
        )

    def test_different_reasons_dont_cross_count(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(tmp_path, stale_status, flap_threshold=3, backoff_max_s=10)
        now = time.time()
        state = {
            "consecutive_failures": 0,
            "next_attempt_after": None,
            "restart_history": [
                {"ts": now - 5, "reason": "zombie_scheduler"},
                {"ts": now - 5, "reason": "zombie_scheduler"},
                {"ts": now - 5, "reason": "stale_status_restart"},
            ],
        }
        assert (
            checker._restart_if_allowed(state, reason="zombie_scheduler")
            is WatchdogAction.RESTART
        )

    def test_history_pruned_past_window(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(
            tmp_path, stale_status, flap_threshold=3, flap_window_s=100, backoff_max_s=10
        )
        now = time.time()
        state = {
            "consecutive_failures": 0,
            "next_attempt_after": None,
            "restart_history": [
                {"ts": now - 500, "reason": "zombie_scheduler"},  # outside 100s window
                {"ts": now - 5, "reason": "zombie_scheduler"},
                {"ts": now - 5, "reason": "zombie_scheduler"},
            ],
        }
        assert (
            checker._restart_if_allowed(state, reason="zombie_scheduler")
            is WatchdogAction.RESTART
        )

    def test_alert_enqueued_once_on_flap(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(tmp_path, stale_status, flap_threshold=3, backoff_max_s=10)
        with patch("genesis.guardian.alert.queue.enqueue_alert") as mock_alert:
            checker._restart_if_allowed(self._seed(3), reason="zombie_scheduler")
        mock_alert.assert_called_once()
        assert mock_alert.call_args.kwargs["dedupe_key"] == "watchdog:flap:zombie_scheduler"
        assert mock_alert.call_args.kwargs["severity"] == "warning"

    def test_record_failure_appends_history(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(tmp_path, stale_status)
        state = {"consecutive_failures": 0, "restart_history": []}
        checker._record_failure(state, reason="zombie_scheduler")
        assert len(state["restart_history"]) == 1
        assert state["restart_history"][0]["reason"] == "zombie_scheduler"

    def test_reset_state_preserves_history(self, tmp_path: Path, fresh_status: Path):
        checker = _make_checker(tmp_path, fresh_status, stabilization_s=0)
        state_file = tmp_path / "watchdog_state.json"
        now = time.time()
        state_file.write_text(
            json.dumps({
                "consecutive_failures": 3,
                "last_restart_at": now - 1000,
                "restart_history": [{"ts": now - 10, "reason": "zombie_scheduler"}],
            })
        )
        checker.check()
        state = json.loads(state_file.read_text())
        assert state["consecutive_failures"] == 0  # healthy reset
        assert len(state["restart_history"]) == 1  # but history preserved

    def test_legacy_state_without_history_ok(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(tmp_path, stale_status, flap_threshold=3)
        action = checker._restart_if_allowed(
            {"consecutive_failures": 0, "next_attempt_after": None},
            reason="zombie_scheduler",
        )
        assert action is WatchdogAction.RESTART  # no restart_history key → no crash


class TestHealthy:
    def test_fresh_status_returns_skip(self, tmp_path: Path, fresh_status: Path):
        checker = _make_checker(tmp_path, fresh_status)
        assert checker.check() is WatchdogAction.SKIP

    def test_resets_failure_counter_on_healthy(self, tmp_path: Path, fresh_status: Path):
        checker = _make_checker(tmp_path, fresh_status)
        # Simulate previous failures
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps({
            "consecutive_failures": 3, "next_attempt_after": None, "last_reason": "test",
        }))
        checker.check()
        state = json.loads(state_file.read_text())
        assert state["consecutive_failures"] == 0


class TestStale:
    def test_stale_status_returns_restart(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(tmp_path, stale_status)
        assert checker.check() is WatchdogAction.RESTART

    def test_missing_status_returns_notify(self, tmp_path: Path):
        checker = _make_checker(tmp_path, tmp_path / "nonexistent.json")
        assert checker.check() is WatchdogAction.NOTIFY

    def test_invalid_json_returns_notify(self, tmp_path: Path):
        bad_file = tmp_path / "status.json"
        bad_file.write_text("not json at all {{{")
        checker = _make_checker(tmp_path, bad_file)
        assert checker.check() is WatchdogAction.NOTIFY

    def test_no_timestamp_returns_notify(self, tmp_path: Path):
        no_ts = tmp_path / "status.json"
        no_ts.write_text(json.dumps({"resilience_state": {}}))
        checker = _make_checker(tmp_path, no_ts)
        assert checker.check() is WatchdogAction.NOTIFY


class TestBackoff:
    def test_max_restarts_returns_notify(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(tmp_path, stale_status, max_restart_attempts=2)
        # Simulate max failures reached
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps({
            "consecutive_failures": 2, "next_attempt_after": None, "last_reason": "test",
        }))
        assert checker.check() is WatchdogAction.NOTIFY

    def test_backoff_period_returns_backoff(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(tmp_path, stale_status)
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps({
            "consecutive_failures": 1,
            "next_attempt_after": time.time() + 9999,
            "last_reason": "test",
        }))
        assert checker.check() is WatchdogAction.BACKOFF

    def test_expired_backoff_allows_restart(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(tmp_path, stale_status)
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps({
            "consecutive_failures": 1,
            "next_attempt_after": time.time() - 10,  # Past
            "last_reason": "test",
        }))
        assert checker.check() is WatchdogAction.RESTART

    def test_failure_increments_counter(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(tmp_path, stale_status)
        checker.check()  # Should be RESTART and increment
        state = json.loads((tmp_path / "watchdog_state.json").read_text())
        assert state["consecutive_failures"] == 1


class TestConfigValidation:
    def test_valid_config_allows_restart(
        self, tmp_path: Path, stale_status: Path, valid_secrets: Path,
    ):
        checker = _make_checker(
            tmp_path, stale_status,
            secrets_path=valid_secrets,
            config_validation=True,
        )
        assert checker.check() is WatchdogAction.RESTART

    def test_missing_secrets_blocks_restart(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(
            tmp_path, stale_status,
            secrets_path=tmp_path / "nonexistent.env",
            config_validation=True,
        )
        assert checker.check() is WatchdogAction.SKIP  # Won't restart with bad config

    def test_placeholder_token_blocks_restart(self, tmp_path: Path, stale_status: Path):
        bad_secrets = tmp_path / "secrets.env"
        bad_secrets.write_text("TELEGRAM_BOT_TOKEN=placeholder\n")
        checker = _make_checker(
            tmp_path, stale_status,
            secrets_path=bad_secrets,
            config_validation=True,
        )
        assert checker.check() is WatchdogAction.SKIP

    def test_validate_config_returns_issues(self, tmp_path: Path):
        checker = _make_checker(
            tmp_path, tmp_path / "status.json",
            secrets_path=tmp_path / "nonexistent.env",
        )
        issues = checker.validate_config()
        assert len(issues) > 0
        assert any("Secrets file missing" in i for i in issues)

    def test_validate_config_no_issues(
        self, tmp_path: Path, valid_secrets: Path,
    ):
        checker = _make_checker(
            tmp_path, tmp_path / "status.json",
            secrets_path=valid_secrets,
        )
        issues = checker.validate_config()
        # May have bridge module issue (not in test env) but secrets should be OK
        assert not any("Secrets" in i for i in issues)


class TestInactiveTargetReasonLabel:
    """The reason string reaches an operator: it is written to `last_reason` in
    the watchdog state file, rendered on the dashboard's degraded card, and
    interpolated into the deploy-defer log line.

    It read `bridge_inactive` while the unit it actually monitors is
    genesis-server (`_detect_genesis_service` prefers genesis-server whenever
    that unit FILE is installed — `is-active` is not consulted). A reader who
    saw the log concluded the watchdog was chasing genesis-bridge, a unit that
    has been dead for two months, and the misdiagnosis cost a whole
    investigation before the code said otherwise.
    """

    def test_reason_names_the_target_not_the_legacy_relay(
        self, tmp_path: Path, fresh_status: Path,
    ):
        checker = _make_checker(tmp_path, fresh_status)
        with (
            patch.object(checker, "_is_bridge_active", return_value=False),
            patch.object(checker, "_bridge_exited_unconfigured", return_value=False),
            patch.object(checker, "_restart_if_allowed") as restart,
        ):
            checker.check()
        assert restart.call_args.kwargs["reason"] == "target_inactive", (
            "the reason is operator-facing; naming a unit this watchdog does not "
            "monitor sends the reader after the wrong service"
        )

    def test_deploy_defer_covers_the_inactive_target_path(
        self, tmp_path: Path, fresh_status: Path,
    ):
        # watchdog.py guards this path with update_in_progress() too, but only
        # the STALE path had a test for it.
        checker = _make_checker(tmp_path, fresh_status)
        with (
            patch.object(checker, "_is_bridge_active", return_value=False),
            patch.object(checker, "_bridge_exited_unconfigured", return_value=False),
            patch("genesis.autonomy.watchdog.update_in_progress", return_value=True),
        ):
            assert checker.check() is WatchdogAction.SKIP


class TestOperatorFacingTextNamesTheTarget:
    """Every journal line this tick emits about the target must name the unit it
    actually monitors.

    The reason string was not the only surface saying "bridge": the stale-status
    warning is the COMMON path (it fires on ordinary degradation, not just an
    inactive unit), so it is the line most likely to be read — and it said
    "bridge may be down" while the watchdog was monitoring genesis-server.
    """

    def test_stale_status_warning_names_the_target(
        self, tmp_path: Path, stale_status: Path, caplog,
    ):
        checker = _make_checker(tmp_path, stale_status)
        checker._target_service = "genesis-server.service"
        with caplog.at_level("WARNING", logger="genesis.autonomy.watchdog"):
            checker.check()
        stale = [r for r in caplog.records if "Status file stale" in r.getMessage()]
        assert stale, "expected the stale-status warning"
        assert "genesis-server.service" in stale[0].getMessage()
        assert "bridge" not in stale[0].getMessage().lower()

    def test_inactive_target_warning_names_the_target(
        self, tmp_path: Path, fresh_status: Path, caplog,
    ):
        checker = _make_checker(tmp_path, fresh_status)
        checker._target_service = "genesis-server.service"
        with (
            patch.object(checker, "_is_bridge_active", return_value=False),
            patch.object(checker, "_bridge_exited_unconfigured", return_value=False),
            caplog.at_level("WARNING", logger="genesis.autonomy.watchdog"),
        ):
            checker.check()
        msgs = [r.getMessage() for r in caplog.records if "not active" in r.getMessage()]
        assert msgs, "expected the inactive-target warning"
        assert "genesis-server.service" in msgs[0]

    def test_unconfigured_exit_notice_names_the_target(
        self, tmp_path: Path, fresh_status: Path, caplog,
    ):
        checker = _make_checker(tmp_path, fresh_status)
        checker._target_service = "genesis-server.service"
        with (
            patch.object(checker, "_is_bridge_active", return_value=False),
            patch.object(checker, "_bridge_exited_unconfigured", return_value=True),
            caplog.at_level("INFO", logger="genesis.autonomy.watchdog"),
        ):
            checker.check()
        msgs = [r.getMessage() for r in caplog.records if "unconfigured" in r.getMessage()]
        assert msgs, "expected the unconfigured-exit notice"
        assert "genesis-server.service" in msgs[0]


class TestLegacyReasonNormalisation:
    """`~/.genesis/watchdog_state.json` survives upgrades, so it still carries the
    reason under its retired name after a rename. Both surfaces that hold one are
    normalised on load: `restart_history` (matched by equality in the flap
    window) and `last_reason` (rendered on the dashboard's degraded card).

    Losing the history match would silently reset the flap counter for a full
    flap_window — granting flap_threshold extra unrestrained restarts to a
    service that is already flapping.
    """

    def _write(self, tmp_path: Path, state: dict) -> Path:
        f = tmp_path / "watchdog_state.json"
        f.write_text(json.dumps(state))
        return f

    def test_history_written_under_the_old_name_still_damps(
        self, tmp_path: Path, stale_status: Path,
    ):
        now = time.time()
        self._write(tmp_path, {
            "consecutive_failures": 0,
            "next_attempt_after": None,
            "restart_history": [
                {"ts": now - 5, "reason": "bridge_inactive"} for _ in range(3)
            ],
        })
        # _make_checker points the checker at tmp_path/"watchdog_state.json",
        # which is exactly what _write created.
        checker = _make_checker(tmp_path, stale_status, flap_threshold=3, backoff_max_s=10)
        assert (
            checker._restart_if_allowed(checker._load_state(), reason="target_inactive")
            is WatchdogAction.BACKOFF
        )

    def test_last_reason_is_healed_for_the_dashboard(self, tmp_path: Path):
        self._write(tmp_path, {"last_reason": "bridge_inactive"})
        checker = _make_checker(tmp_path, tmp_path / "status.json")
        assert checker._load_state()["last_reason"] == "target_inactive"

    def test_unrelated_reasons_pass_through_untouched(self, tmp_path: Path):
        self._write(tmp_path, {
            "last_reason": "zombie_scheduler",
            "restart_history": [{"ts": 1.0, "reason": "stale_status_restart"}],
        })
        checker = _make_checker(tmp_path, tmp_path / "status.json")
        state = checker._load_state()
        assert state["last_reason"] == "zombie_scheduler"
        assert state["restart_history"][0]["reason"] == "stale_status_restart"

    def test_a_malformed_history_entry_does_not_raise(self, tmp_path: Path):
        # The file is hand-editable and shared with the dashboard; a non-dict
        # entry must not take the whole tick down.
        #
        # This assertion used to be `== ["not-a-dict", None]` — it proved LOAD
        # survives, which was never where the crash was. Three sites filter the
        # history with `h.get("reason")` and `now - h.get("ts", 0)`, so the
        # entry took the watchdog down on the next DECISION instead. Assert
        # through the decision path, not the load.
        self._write(tmp_path, {
            "consecutive_failures": 0,
            "next_attempt_after": None,
            "restart_history": ["not-a-dict", None],
        })
        checker = _make_checker(tmp_path, tmp_path / "status.json")
        state = checker._load_state()
        assert state["restart_history"] == [], "unreadable entries must be dropped"
        # The real crash site: this raised AttributeError before the fix.
        assert (
            checker._restart_if_allowed(state, reason="target_inactive")
            is WatchdogAction.RESTART
        )

    @pytest.mark.parametrize(
        "bad_ts", ["yesterday", None, True, [1], {"t": 1}],
        ids=["str", "none", "bool", "list", "dict"],
    )
    def test_a_non_numeric_timestamp_is_dropped(self, tmp_path: Path, bad_ts: object):
        """`now - h.get("ts", 0)` raises TypeError on anything unsubtractable.

        `True` is in the set deliberately: bool is a subclass of int, so a naive
        `isinstance(ts, int)` check admits it, and a timestamp of True is not a
        time even though the arithmetic happens to work.
        """
        self._write(tmp_path, {
            "consecutive_failures": 0,
            "next_attempt_after": None,
            "restart_history": [{"ts": bad_ts, "reason": "x"}],
        })
        checker = _make_checker(tmp_path, tmp_path / "status.json")
        state = checker._load_state()
        assert state["restart_history"] == []
        assert (
            checker._restart_if_allowed(state, reason="target_inactive")
            is WatchdogAction.RESTART
        )

    @pytest.mark.parametrize(
        "bad_ts",
        [
            10**309, -(10**309), float("inf"), float("-inf"), float("nan"),
            1e300, 4_102_444_800.0,  # 2100-01-01 UTC: finite and far in the future
        ],
        ids=["huge-int", "huge-negative-int", "inf", "-inf", "nan", "1e300", "year-2100"],
    )
    def test_an_unusable_numeric_timestamp_is_dropped(
        self, tmp_path: Path, stale_status: Path, bad_ts: object,
    ):
        """A number can still break the flap arithmetic.

        JSON round-trips an integer too large for a float (``now - ts`` raises
        OverflowError) and ``Infinity`` (an infinite ``last_ts`` keeps the flap
        backoff deadline in the future forever, so the target is never
        restarted). A finite far-future timestamp does the same: ``now - ts`` is
        negative, so the flap window counts it on every tick. Three same-reason
        entries put each on the decision path.
        """
        self._write(tmp_path, {
            "consecutive_failures": 0,
            "next_attempt_after": None,
            "restart_history": [
                {"ts": bad_ts, "reason": "target_inactive"} for _ in range(3)
            ],
        })
        checker = _make_checker(tmp_path, stale_status, flap_threshold=3, backoff_max_s=10)
        state = checker._load_state()
        assert state["restart_history"] == []
        assert (
            checker._restart_if_allowed(state, reason="target_inactive")
            is WatchdogAction.RESTART
        )

    @pytest.mark.parametrize("bad_reason", [[], {"r": 1}], ids=["list", "dict"])
    def test_an_unhashable_history_reason_does_not_raise(
        self, tmp_path: Path, bad_reason: object,
    ):
        self._write(tmp_path, {
            "consecutive_failures": 0,
            "next_attempt_after": None,
            "restart_history": [{"ts": time.time() - 5, "reason": bad_reason}],
        })
        checker = _make_checker(tmp_path, tmp_path / "status.json")
        state = checker._load_state()
        assert state["restart_history"][0]["reason"] == bad_reason
        assert (
            checker._restart_if_allowed(state, reason="target_inactive")
            is WatchdogAction.RESTART
        )

    @pytest.mark.parametrize("bad_reason", [[], {"r": 1}], ids=["list", "dict"])
    def test_an_unhashable_last_reason_does_not_raise(
        self, tmp_path: Path, bad_reason: object,
    ):
        self._write(tmp_path, {"last_reason": bad_reason})
        checker = _make_checker(tmp_path, tmp_path / "status.json")
        assert checker._load_state()["last_reason"] == bad_reason

    def test_a_malformed_neighbour_does_not_discard_real_history(
        self, tmp_path: Path, stale_status: Path,
    ):
        """Dropping the whole list would silently reset flap damping.

        A corrupt write next to three genuine entries must not hand a flapping
        service `flap_threshold` more unrestrained restarts — which is the exact
        failure this class's docstring says the normalisation exists to prevent.
        """
        now = time.time()
        self._write(tmp_path, {
            "consecutive_failures": 0,
            "next_attempt_after": None,
            "restart_history": (
                ["not-a-dict"]
                + [{"ts": now - 5, "reason": "target_inactive"} for _ in range(3)]
                + [{"ts": "bad", "reason": "target_inactive"}]
            ),
        })
        checker = _make_checker(tmp_path, stale_status, flap_threshold=3, backoff_max_s=10)
        state = checker._load_state()
        assert len(state["restart_history"]) == 3, "the valid entries must survive"
        assert (
            checker._restart_if_allowed(state, reason="target_inactive")
            is WatchdogAction.BACKOFF
        ), "damping must still fire — the malformed neighbours must not reset it"


class TestTargetActiveCheck:
    def test_inactive_bridge_triggers_restart(self, tmp_path: Path, fresh_status: Path):
        """If the target is inactive, skip staleness check and go to restart."""
        checker = _make_checker(tmp_path, fresh_status)
        with patch.object(checker, "_is_bridge_active", return_value=False):
            assert checker.check() is WatchdogAction.RESTART

    def test_active_bridge_uses_normal_flow(self, tmp_path: Path, fresh_status: Path):
        """If the target is active and status fresh, return SKIP."""
        checker = _make_checker(tmp_path, fresh_status)
        with patch.object(checker, "_is_bridge_active", return_value=True):
            assert checker.check() is WatchdogAction.SKIP

    def test_unknown_bridge_uses_normal_flow(self, tmp_path: Path, fresh_status: Path):
        """If target status is unknown (None), fall through to staleness check."""
        checker = _make_checker(tmp_path, fresh_status)
        with patch.object(checker, "_is_bridge_active", return_value=None):
            assert checker.check() is WatchdogAction.SKIP


class TestCheckRecording:
    def test_check_records_last_check_at(self, tmp_path: Path, fresh_status: Path):
        """Every check() writes last_check_at to state file."""
        checker = _make_checker(tmp_path, fresh_status)
        checker.check()
        state = json.loads((tmp_path / "watchdog_state.json").read_text())
        assert "last_check_at" in state
        assert state["last_check_at"] is not None

    def test_reset_state_includes_last_check_at(self, tmp_path: Path, fresh_status: Path):
        """_reset_state includes last_check_at timestamp."""
        checker = _make_checker(tmp_path, fresh_status)
        # First write some state
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps({
            "consecutive_failures": 3, "next_attempt_after": None, "last_reason": "test",
        }))
        checker.check()  # Fresh → resets state
        state = json.loads(state_file.read_text())
        assert state["consecutive_failures"] == 0
        assert "last_check_at" in state
        assert state["last_check_at"] is not None


class TestStabilizationCooldown:
    def test_no_reset_during_stabilization(self, tmp_path: Path, fresh_status: Path):
        """If a restart happened recently, don't reset failure counter on healthy."""
        checker = _make_checker(tmp_path, fresh_status, stabilization_s=600)
        state_file = tmp_path / "watchdog_state.json"
        # Simulate a recent restart with failures
        state_file.write_text(json.dumps({
            "consecutive_failures": 2,
            "next_attempt_after": None,
            "last_reason": "stale_status_restart",
            "last_restart_at": time.time() - 60,  # 60s ago, within 600s cooldown
            "last_check_at": None,
        }))
        checker.check()  # Fresh status -> would normally reset
        state = json.loads(state_file.read_text())
        # Failure count should NOT be reset
        assert state["consecutive_failures"] == 2

    def test_reset_after_stabilization_window(self, tmp_path: Path, fresh_status: Path):
        """After the stabilization window passes, reset normally."""
        checker = _make_checker(tmp_path, fresh_status, stabilization_s=60)
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps({
            "consecutive_failures": 2,
            "next_attempt_after": None,
            "last_reason": "stale_status_restart",
            "last_restart_at": time.time() - 120,  # 120s ago, past 60s cooldown
            "last_check_at": None,
        }))
        checker.check()
        state = json.loads(state_file.read_text())
        assert state["consecutive_failures"] == 0

    def test_reset_without_prior_restart(self, tmp_path: Path, fresh_status: Path):
        """No prior restart -> reset normally."""
        checker = _make_checker(tmp_path, fresh_status, stabilization_s=600)
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps({
            "consecutive_failures": 2,
            "next_attempt_after": None,
            "last_reason": "test",
            "last_restart_at": None,
            "last_check_at": None,
        }))
        checker.check()
        state = json.loads(state_file.read_text())
        assert state["consecutive_failures"] == 0

    def test_failure_records_last_restart_at(self, tmp_path: Path, stale_status: Path):
        checker = _make_checker(tmp_path, stale_status)
        checker.check()  # Stale -> RESTART -> records failure
        state = json.loads((tmp_path / "watchdog_state.json").read_text())
        assert "last_restart_at" in state
        assert state["last_restart_at"] is not None
        assert isinstance(state["last_restart_at"], float)


class TestYamlLoading:
    def test_load_from_real_config(self):
        config_path = Path(__file__).resolve().parent.parent.parent / "config" / "autonomy.yaml"
        if not config_path.exists():
            pytest.skip("Config file not at expected path")
        checker = WatchdogChecker.from_yaml(config_path)
        assert checker._staleness_threshold == 900

    def test_load_missing_file(self, tmp_path: Path):
        checker = WatchdogChecker.from_yaml(tmp_path / "nonexistent.yaml")
        # Falls back to defaults
        assert checker._staleness_threshold == 300


class TestPageCacheReclaim:
    @pytest.fixture(autouse=True)
    def _reset_reclaim_cooldown(self, tmp_path: Path, monkeypatch):
        """Point the persisted reclaim-cooldown sidecar at a fresh tmp file so
        each test starts with no prior reclaim (cooldown expired) and never
        touches the real ~/.genesis state."""
        import genesis.autonomy.watchdog as w
        monkeypatch.setattr(w, "_RECLAIM_STATE_PATH", tmp_path / "watchdog_reclaim.json")

    def test_reclaim_succeeds_when_path_exists(self, tmp_path: Path):
        reclaim_file = tmp_path / "memory.reclaim"
        reclaim_file.write_text("")
        with patch("genesis.autonomy.watchdog.Path", return_value=reclaim_file):
            # "1G" gets capped to "256M"
            assert reclaim_page_cache("1G") is True
            assert reclaim_file.read_text() == "256M"

    def test_reclaim_fails_gracefully(self):
        with patch("genesis.autonomy.watchdog.Path") as mock_path:
            mock_reclaim = mock_path.return_value
            mock_reclaim.exists.return_value = True
            mock_reclaim.write_text.side_effect = OSError("Permission denied")
            assert reclaim_page_cache() is False

    def test_reclaim_missing_path(self):
        with patch("genesis.autonomy.watchdog.Path") as mock_path:
            mock_path.return_value.exists.return_value = False
            assert reclaim_page_cache() is False

    def test_reclaim_cooldown_persists_across_process_restart(self, tmp_path: Path):
        """Regression for the dead module-global cooldown: the watchdog is a
        systemd *oneshot* (fresh process each run), so the cooldown must be read
        from the persisted sidecar, not in-memory state. A recent persisted
        reclaim must block a new reclaim even with no in-process history."""
        import genesis.autonomy.watchdog as w
        # Seed a recent reclaim in the sidecar, as a prior oneshot run would have.
        w._RECLAIM_STATE_PATH.write_text(json.dumps({"last_reclaim_at": time.time()}))

        reclaim_file = tmp_path / "memory.reclaim"
        reclaim_file.write_text("")  # exists + writable → would reclaim if cooldown ignored
        with patch("genesis.autonomy.watchdog.Path", return_value=reclaim_file):
            assert reclaim_page_cache("256M") is False  # in cooldown from the sidecar
        assert reclaim_file.read_text() == ""  # and it did NOT write to the cgroup file

    def test_reclaim_persists_timestamp_on_success(self, tmp_path: Path):
        """A successful reclaim records its time to the sidecar so the NEXT
        oneshot run sees the cooldown."""
        import genesis.autonomy.watchdog as w
        reclaim_file = tmp_path / "memory.reclaim"
        reclaim_file.write_text("")
        with patch("genesis.autonomy.watchdog.Path", return_value=reclaim_file):
            assert reclaim_page_cache("128M") is True
        saved = json.loads(w._RECLAIM_STATE_PATH.read_text())
        assert abs(saved["last_reclaim_at"] - time.time()) < 5

    def test_reclaim_corrupt_sidecar_fails_open(self, tmp_path: Path):
        """A corrupt/unreadable sidecar is treated as 'never reclaimed' (reclaim
        allowed) — it must never crash the watchdog."""
        import genesis.autonomy.watchdog as w
        w._RECLAIM_STATE_PATH.write_text("{not valid json")
        reclaim_file = tmp_path / "memory.reclaim"
        reclaim_file.write_text("")
        with patch("genesis.autonomy.watchdog.Path", return_value=reclaim_file):
            assert reclaim_page_cache("128M") is True

    def test_reclaim_not_wedged_by_future_timestamp(self, tmp_path: Path):
        """A FUTURE persisted timestamp (pre-NTP boot clock skew / backward clock
        jump) must NOT wedge reclaim off: negative elapsed is treated as expired
        so the cooldown self-heals in one cycle rather than blocking for up to an
        hour during real memory pressure."""
        import genesis.autonomy.watchdog as w
        w._RECLAIM_STATE_PATH.write_text(json.dumps({"last_reclaim_at": time.time() + 3600}))
        reclaim_file = tmp_path / "memory.reclaim"
        reclaim_file.write_text("")
        with patch("genesis.autonomy.watchdog.Path", return_value=reclaim_file):
            assert reclaim_page_cache("128M") is True  # not wedged
        # and it re-persisted a sane now-based timestamp, healing the cooldown
        saved = json.loads(w._RECLAIM_STATE_PATH.read_text())
        assert saved["last_reclaim_at"] <= time.time() + 1


class TestGetContainerMemory:
    def test_reads_cgroup_files(self, tmp_path: Path):
        current_file = tmp_path / "memory.current"
        max_file = tmp_path / "memory.max"
        current_file.write_text("8000000000\n")
        max_file.write_text("24000000000\n")

        with patch("genesis.autonomy.watchdog.Path") as mock_path:
            def path_factory(p):
                if "memory.current" in str(p):
                    return current_file
                if "memory.max" in str(p):
                    return max_file
                return Path(p)
            mock_path.side_effect = path_factory
            result = get_container_memory()

        # Can't easily mock Path() for this function, test real cgroup instead
        result = get_container_memory()
        if result is not None:
            current, limit = result
            assert current > 0
            assert limit > 0

    def test_returns_none_on_missing_files(self):
        with patch("genesis.autonomy.watchdog.Path") as mock_path:
            mock_path.return_value.read_text.side_effect = OSError
            # get_container_memory uses Path() directly, not the mock
            # Just verify it doesn't raise
            result = get_container_memory()
            # Result depends on whether real cgroup files exist
            assert result is None or isinstance(result, tuple)


class TestMemoryPressureCheck:
    def test_reclaims_at_80_percent(self, tmp_path: Path, fresh_status: Path):
        checker = _make_checker(tmp_path, fresh_status)
        with (
            patch("genesis.autonomy.watchdog.get_container_anon_memory",
                  return_value=(20_000_000_000, 24_000_000_000)),  # 83%
            patch("genesis.autonomy.watchdog.reclaim_page_cache") as mock_reclaim,
        ):
            checker._check_memory_pressure()
            mock_reclaim.assert_called_once_with("128M")

    def test_reclaims_256m_at_90_percent(self, tmp_path: Path, fresh_status: Path):
        checker = _make_checker(tmp_path, fresh_status)
        with (
            patch("genesis.autonomy.watchdog.get_container_anon_memory",
                  return_value=(22_000_000_000, 24_000_000_000)),  # 91%
            patch("genesis.autonomy.watchdog.reclaim_page_cache") as mock_reclaim,
        ):
            checker._check_memory_pressure()
            mock_reclaim.assert_called_once_with("256M")

    def test_no_reclaim_below_80_percent(self, tmp_path: Path, fresh_status: Path):
        checker = _make_checker(tmp_path, fresh_status)
        with (
            patch("genesis.autonomy.watchdog.get_container_anon_memory",
                  return_value=(15_000_000_000, 24_000_000_000)),  # 62%
            patch("genesis.autonomy.watchdog.reclaim_page_cache") as mock_reclaim,
        ):
            checker._check_memory_pressure()
            mock_reclaim.assert_not_called()

    def test_handles_no_memory_info(self, tmp_path: Path, fresh_status: Path):
        checker = _make_checker(tmp_path, fresh_status)
        with patch("genesis.autonomy.watchdog.get_container_anon_memory", return_value=None):
            checker._check_memory_pressure()  # Should not raise


class TestZombieSuppressionDuringHeavyWorkload:
    """Zombie scheduler detection should be suppressed during heavy workloads."""

    def _write_status_with_zombie(
        self, path: Path, *, heavy_workload=None, uptime_s=None,
    ) -> Path:
        """Write a fresh status.json with stale surplus heartbeat (zombie)."""
        old_time = datetime.now(UTC) - timedelta(minutes=20)
        data = {
            "timestamp": datetime.now(UTC).isoformat(),
            "resilience_state": {"cloud": "NORMAL", "memory": "NORMAL"},
            "human_summary": "All systems normal.",
            "scheduler_heartbeats": {
                "surplus": old_time.isoformat(),  # 20 min stale = zombie
            },
        }
        if heavy_workload is not None:
            data["heavy_workload"] = heavy_workload
        if uptime_s is not None:
            data["uptime_s"] = uptime_s
        status_file = path / "status.json"
        status_file.write_text(json.dumps(data))
        return status_file

    def test_zombie_skipped_during_heavy_workload(self, tmp_path: Path):
        status = self._write_status_with_zombie(tmp_path, heavy_workload="dream_cycle")
        checker = _make_checker(tmp_path, status)
        result = checker.check()
        assert result == WatchdogAction.SKIP

    def test_zombie_restarts_without_heavy_workload(self, tmp_path: Path):
        status = self._write_status_with_zombie(tmp_path)
        secrets = tmp_path / "secrets.env"
        secrets.write_text("TELEGRAM_BOT_TOKEN=12345:ABC\n")
        checker = _make_checker(tmp_path, status, secrets_path=secrets)
        result = checker.check()
        assert result == WatchdogAction.RESTART

    def test_zombie_skipped_during_stabilization(self, tmp_path: Path):
        status = self._write_status_with_zombie(tmp_path, uptime_s=30)
        checker = _make_checker(tmp_path, status, stabilization_s=120)
        result = checker.check()
        assert result == WatchdogAction.SKIP


class TestRestartBridge:
    """restart_bridge verifies actual service state instead of trusting the
    systemctl client's exit (regression: a slow-but-successful restart used to
    return -1 → exit 255 → watchdog unit `failed`)."""

    def test_clean_restart_returns_zero(self):
        from genesis.autonomy import watchdog as wd

        completed = MagicMock(returncode=0, stderr="", stdout="ActiveState=active\n")
        with patch.object(wd.subprocess, "run", return_value=completed) as run, \
                patch.object(wd, "_wait_until_active") as wait:
            assert wd.restart_bridge("genesis-server.service") == 0
            assert run.call_args.args[0][:3] == ["systemctl", "--user", "restart"]
            wait.assert_not_called()  # clean exit needs no verification

    def test_timeout_then_active_returns_zero(self):
        from genesis.autonomy import watchdog as wd

        timeout = subprocess.TimeoutExpired(cmd=["systemctl"], timeout=120)
        with patch.object(wd.subprocess, "run", side_effect=timeout), \
                patch.object(wd, "_wait_until_active", return_value=True):
            # Killing the client doesn't abort the systemd job; it came up.
            assert wd.restart_bridge("genesis-server.service") == 0

    def test_timeout_then_not_active_returns_one(self):
        from genesis.autonomy import watchdog as wd

        timeout = subprocess.TimeoutExpired(cmd=["systemctl"], timeout=120)
        with patch.object(wd.subprocess, "run", side_effect=timeout), \
                patch.object(wd, "_wait_until_active", return_value=False):
            assert wd.restart_bridge("genesis-server.service") == 1

    def test_nonzero_then_active_returns_zero(self):
        from genesis.autonomy import watchdog as wd

        failed = MagicMock(returncode=1, stderr="boom")
        with patch.object(wd.subprocess, "run", return_value=failed), \
                patch.object(wd, "_wait_until_active", return_value=True):
            assert wd.restart_bridge("genesis-server.service") == 0

    def test_systemctl_missing_returns_minus_two(self):
        from genesis.autonomy import watchdog as wd

        with patch.object(wd.subprocess, "run", side_effect=FileNotFoundError()):
            assert wd.restart_bridge("genesis-server.service") == -2

    def test_wait_until_active_polls_until_active(self):
        from genesis.autonomy import watchdog as wd

        inactive = MagicMock(stdout="activating")
        active = MagicMock(stdout="active")
        with patch.object(wd.subprocess, "run", side_effect=[inactive, active]), \
                patch.object(wd.time, "sleep"):
            assert wd._wait_until_active("genesis-server.service", timeout_s=30) is True


class TestNetworkSuppression:
    """PR-2: zombie-restart suppression during a network outage (F4/F7).

    Unit-tests the guard directly: it must suppress ONLY on a FRESH degraded/
    offline probe, and fail toward restart on absent / stale / normal / garbled
    connectivity — the safety-critical over-suppression path.
    """

    @pytest.fixture(autouse=True)
    def _fixed_tuning(self, monkeypatch):
        # Pin the staleness threshold (3× steady = 360s) so the fresh/stale
        # boundary is independent of any local resilience.yaml overlay.
        from genesis.resilience import network_config

        monkeypatch.setattr(
            network_config, "structural",
            lambda cfg=None: network_config.NetworkTuning(
                dns_tcp_anchors=("a",), ip_anchors=("b",), probe_port=443,
                probe_timeout_s=3, fast_cadence_s=20, steady_cadence_s=120,
                offline_all_fail_rounds=2, online_clean_rounds=3,
                stable_online_s=300, merge_gap_s=600,
            ),
        )

    def _checker(self, tmp_path: Path, fresh_status: Path) -> WatchdogChecker:
        return _make_checker(tmp_path, fresh_status)

    def _net(self, state: str, *, age_s: float) -> dict:
        ts = (datetime.now(UTC) - timedelta(seconds=age_s)).isoformat()
        return {"state": state, "last_probe_at": ts}

    def test_fresh_offline_suppresses(self, tmp_path: Path, fresh_status: Path):
        c = self._checker(tmp_path, fresh_status)
        assert c._network_suppresses_restart({"network": self._net("OFFLINE", age_s=10)}) is True

    def test_fresh_degraded_suppresses(self, tmp_path: Path, fresh_status: Path):
        c = self._checker(tmp_path, fresh_status)
        assert c._network_suppresses_restart({"network": self._net("DEGRADED", age_s=10)}) is True

    def test_fresh_normal_does_not_suppress(self, tmp_path: Path, fresh_status: Path):
        c = self._checker(tmp_path, fresh_status)
        assert c._network_suppresses_restart({"network": self._net("NORMAL", age_s=10)}) is False

    def test_absent_network_does_not_suppress(self, tmp_path: Path, fresh_status: Path):
        c = self._checker(tmp_path, fresh_status)
        assert c._network_suppresses_restart({}) is False

    def test_stale_offline_does_not_suppress(self, tmp_path: Path, fresh_status: Path):
        # F4: a dead sentinel freezes the field OFFLINE while the status-writer
        # keeps the file fresh — must NOT strand a wedged server unrestarted.
        c = self._checker(tmp_path, fresh_status)
        assert c._network_suppresses_restart(
            {"network": self._net("OFFLINE", age_s=10_000)}
        ) is False

    def test_garbled_timestamp_does_not_suppress(self, tmp_path: Path, fresh_status: Path):
        c = self._checker(tmp_path, fresh_status)
        assert c._network_suppresses_restart(
            {"network": {"state": "OFFLINE", "last_probe_at": "nonsense"}}
        ) is False

    def test_missing_timestamp_does_not_suppress(self, tmp_path: Path, fresh_status: Path):
        c = self._checker(tmp_path, fresh_status)
        assert c._network_suppresses_restart({"network": {"state": "OFFLINE"}}) is False

    def test_future_timestamp_does_not_suppress(self, tmp_path: Path, fresh_status: Path):
        # Codex F6: a future last_probe_at (clock skew / bad data) yields negative
        # age — must fail toward restart, not suppress.
        c = self._checker(tmp_path, fresh_status)
        future = (datetime.now(UTC) + timedelta(seconds=300)).isoformat()
        assert c._network_suppresses_restart(
            {"network": {"state": "OFFLINE", "last_probe_at": future}}
        ) is False


# --- Down-vs-starved liveness distinguisher --------------------------------------


class _FakeResp:
    """Minimal opener.open() context-manager stand-in."""

    def __init__(self, status: int, payload: dict):
        self.status = status
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def _opener_returning(status: int, payload: dict):
    def _f(*_a, **_k):
        return _FakeResp(status, payload)

    return _f


def _liveness_checker(tmp_path: Path, status_file: Path, target: str = "genesis-server.service"):
    """A checker with a DETERMINISTIC target (so _targets_server doesn't depend on
    the host's real systemd) and config_validation off (so the restart path lands
    on RESTART, not a validation SKIP)."""
    c = _make_checker(tmp_path, status_file)
    c._target_service = target
    return c


class TestProbeLivenessClassification:
    """The verdict machine, exercised directly by faking urllib.request.urlopen.

    (The autouse _liveness_probe_refused fixture defaults urlopen to refused; each
    test overrides it for the verdict it exercises.)"""

    def _checker(self, tmp_path: Path) -> WatchdogChecker:
        return _make_checker(tmp_path, tmp_path / "status.json")

    def test_connection_refused_is_down(self, tmp_path: Path):
        # The autouse fixture already raises URLError(ConnectionRefusedError).
        verdict, block = self._checker(tmp_path)._probe_liveness()
        assert verdict == "down"
        assert block is None

    def test_timeout_is_unknown(self, tmp_path: Path):
        with patch("urllib.request.OpenerDirector.open", side_effect=TimeoutError("slow")):
            verdict, _ = self._checker(tmp_path)._probe_liveness()
        assert verdict == "unknown"

    def test_non_200_is_unknown(self, tmp_path: Path):
        with patch("urllib.request.OpenerDirector.open", _opener_returning(503, {})):
            verdict, _ = self._checker(tmp_path)._probe_liveness()
        assert verdict == "unknown"

    def test_null_loop_is_unknown(self, tmp_path: Path):
        # loop:null (sampler never published) must NOT read as healthy.
        with patch("urllib.request.OpenerDirector.open", _opener_returning(200, {"loop": None})):
            verdict, _ = self._checker(tmp_path)._probe_liveness()
        assert verdict == "unknown"

    def test_fresh_low_lag_is_responsive(self, tmp_path: Path):
        payload = {"loop": {"lag_ms": 12.0, "sample_age_s": 0.5, "lagging": False}}
        with patch("urllib.request.OpenerDirector.open", _opener_returning(200, payload)):
            verdict, _ = self._checker(tmp_path)._probe_liveness()
        assert verdict == "responsive"

    def test_fresh_high_lag_is_starved(self, tmp_path: Path):
        payload = {"loop": {"lag_ms": 4200.0, "sample_age_s": 1.0, "lagging": True}}
        with patch("urllib.request.OpenerDirector.open", _opener_returning(200, payload)):
            verdict, block = self._checker(tmp_path)._probe_liveness()
        assert verdict == "starved"
        assert block["lag_ms"] == 4200.0

    def test_lagging_flag_below_floor_is_responsive(self, tmp_path: Path):
        # Warn-level lag (sampler's 250ms 'lagging' flag) is BELOW the 1000ms
        # suppress floor → NOT starved. Suppression honors the configured floor
        # only, never the sampler's independently-tunable warn flag.
        payload = {"loop": {"lag_ms": 300.0, "sample_age_s": 1.0, "lagging": True}}
        with patch("urllib.request.OpenerDirector.open", _opener_returning(200, payload)):
            verdict, _ = self._checker(tmp_path)._probe_liveness()
        assert verdict == "responsive"

    def test_stale_sample_is_wedged(self, tmp_path: Path):
        # High lag but the sample itself is old → the sampler stopped → wedged.
        payload = {"loop": {"lag_ms": 5000.0, "sample_age_s": 500.0, "lagging": True}}
        with patch("urllib.request.OpenerDirector.open", _opener_returning(200, payload)):
            verdict, _ = self._checker(tmp_path)._probe_liveness()
        assert verdict == "wedged"


class TestLivenessRestartGate:
    """check() → _restart_if_allowed consulting the probe. Every verdict except
    'starved' must still reach the normal restart path (fail-open)."""

    def _stale(self, tmp_path: Path):
        return _liveness_checker(tmp_path, _stale_file(tmp_path))

    def test_starved_suppresses_stale_restart(self, tmp_path: Path):
        c = self._stale(tmp_path)
        payload = {"loop": {"lag_ms": 4200.0, "sample_age_s": 1.0, "lagging": True,
                            "executor": {"pending": 30}}}
        with (
            patch("urllib.request.OpenerDirector.open", _opener_returning(200, payload)),
            patch.object(c, "_alert_starved") as alert,
        ):
            action = c.check()
        assert action is WatchdogAction.SKIP
        alert.assert_called_once()
        state = json.loads((tmp_path / "watchdog_state.json").read_text())
        assert state["starved_skips"] == 1
        # A suppressed cycle must NOT burn the restart/backoff counter.
        assert state.get("consecutive_failures", 0) == 0

    def test_starved_suppression_requires_persisted_counter(self, tmp_path: Path):
        # Same class as the bootstrap-grace persistence gate (Codex P2,
        # PR #1858): a suppression whose counter did not land is unbounded on a
        # box with a failing state write — fall through to restart instead.
        c = self._stale(tmp_path)
        payload = {"loop": {"lag_ms": 4200.0, "sample_age_s": 1.0, "lagging": True,
                            "executor": {"pending": 30}}}
        with (
            patch("urllib.request.OpenerDirector.open", _opener_returning(200, payload)),
            patch.object(c, "_alert_starved") as alert,
            patch.object(WatchdogChecker, "_save_state", return_value=False),
        ):
            action = c.check()
        assert action is WatchdogAction.RESTART
        alert.assert_not_called()

    def test_starved_suppression_is_bounded(self, tmp_path: Path):
        c = self._stale(tmp_path)
        # Pre-seed the counter at the cap so the next starved cycle exceeds it.
        (tmp_path / "watchdog_state.json").write_text(json.dumps({
            "consecutive_failures": 0, "next_attempt_after": None,
            "restart_history": [], "starved_skips": 6,
        }))
        payload = {"loop": {"lag_ms": 4200.0, "sample_age_s": 1.0, "lagging": True}}
        with patch("urllib.request.OpenerDirector.open", _opener_returning(200, payload)):
            action = c.check()
        # Past the bound → restart anyway; _record_failure resets the counter.
        assert action is WatchdogAction.RESTART
        state = json.loads((tmp_path / "watchdog_state.json").read_text())
        assert state["starved_skips"] == 0

    def test_non_starved_verdict_resets_skips_even_under_backoff(self, tmp_path: Path):
        """A non-starved verdict must reset starved_skips (it means CONSECUTIVE
        starved skips) even when the fall-through lands in a backoff window where
        _record_failure never runs — otherwise a stale count would accumulate."""
        c = self._stale(tmp_path)
        future = time.time() + 9999
        (tmp_path / "watchdog_state.json").write_text(json.dumps({
            "consecutive_failures": 1, "next_attempt_after": future,
            "restart_history": [], "starved_skips": 3,
        }))
        payload = {"loop": {"lag_ms": 5.0, "sample_age_s": 0.5, "lagging": False}}
        with patch("urllib.request.OpenerDirector.open", _opener_returning(200, payload)):
            action = c.check()
        assert action is WatchdogAction.BACKOFF  # backoff active → no restart, no _record_failure
        state = json.loads((tmp_path / "watchdog_state.json").read_text())
        assert state["starved_skips"] == 0  # reset by the gate, not by _record_failure

    def test_wedged_restarts(self, tmp_path: Path):
        c = self._stale(tmp_path)
        payload = {"loop": {"lag_ms": 5000.0, "sample_age_s": 500.0, "lagging": True}}
        with patch("urllib.request.OpenerDirector.open", _opener_returning(200, payload)):
            assert c.check() is WatchdogAction.RESTART

    def test_responsive_restarts(self, tmp_path: Path):
        # status.json stale but loop fine = the status-writer task died; restart.
        c = self._stale(tmp_path)
        payload = {"loop": {"lag_ms": 10.0, "sample_age_s": 0.5, "lagging": False}}
        with patch("urllib.request.OpenerDirector.open", _opener_returning(200, payload)):
            assert c.check() is WatchdogAction.RESTART

    def test_unknown_restarts(self, tmp_path: Path):
        c = self._stale(tmp_path)
        with patch("urllib.request.OpenerDirector.open", side_effect=TimeoutError("slow")):
            assert c.check() is WatchdogAction.RESTART

    def test_down_restarts(self, tmp_path: Path):
        # The autouse fixture already yields 'down' (connection refused).
        c = self._stale(tmp_path)
        assert c.check() is WatchdogAction.RESTART

    def test_zombie_starved_suppresses(self, tmp_path: Path):
        c = _liveness_checker(tmp_path, _zombie_file(tmp_path))
        payload = {"loop": {"lag_ms": 4200.0, "sample_age_s": 1.0, "lagging": True}}
        with (
            patch("urllib.request.OpenerDirector.open", _opener_returning(200, payload)),
            patch.object(c, "_alert_starved"),
        ):
            assert c.check() is WatchdogAction.SKIP

    def test_inactive_target_never_probes(self, tmp_path: Path):
        # service down = definitionally dead; the probe is not consulted.
        c = _liveness_checker(tmp_path, _stale_file(tmp_path))
        with (
            patch.object(c, "_is_bridge_active", return_value=False),
            patch.object(c, "_bridge_exited_unconfigured", return_value=False),
            patch.object(c, "_probe_liveness") as probe,
        ):
            action = c.check()
        probe.assert_not_called()
        assert action is WatchdogAction.RESTART

    def test_relay_target_never_probes(self, tmp_path: Path):
        # A legacy relay-only install: the server-loop probe is meaningless.
        c = _liveness_checker(tmp_path, _stale_file(tmp_path), target="genesis-bridge.service")
        with patch.object(c, "_probe_liveness") as probe:
            action = c.check()
        probe.assert_not_called()
        assert action is WatchdogAction.RESTART


class TestLivenessConfig:
    def test_from_yaml_loads_liveness_keys(self):
        # The shipped config/autonomy.yaml carries the liveness knobs.
        c = WatchdogChecker.from_yaml()
        assert c._liveness_lag_suppress_ms == 1000
        assert c._liveness_sample_stale_s == 120
        assert c._liveness_max_starved_skips == 6
        assert c._liveness_url.endswith("/api/genesis/liveness")


def _stale_file(tmp_path: Path) -> Path:
    """A stale status.json (20 min old) at a fixed path per tmp_path."""
    p = tmp_path / "status.json"
    old = datetime.now(UTC) - timedelta(minutes=20)
    p.write_text(json.dumps({"timestamp": old.isoformat()}))
    return p


def _zombie_file(tmp_path: Path) -> Path:
    """Fresh status.json but with a stale scheduler heartbeat (zombie scheduler),
    past stabilization, no heavy workload, no network suppression."""
    p = tmp_path / "status.json"
    now = datetime.now(UTC)
    old = now - timedelta(minutes=30)
    p.write_text(json.dumps({
        "timestamp": now.isoformat(),
        "uptime_s": 99999,
        "scheduler_heartbeats": {"surplus": old.isoformat()},
    }))
    return p


# ── T-W: systemd's own start is never cut short (#3492 D2a-2, F3) ────────────

_REAL_UNIT_STARTING = WatchdogChecker._unit_starting
_REAL_IS_BRIDGE_ACTIVE = WatchdogChecker._is_bridge_active


def _show(active: str, sub: str, age_s: float, restarts: int = 0) -> MagicMock:
    stamp = int((time.monotonic() - age_s) * 1e6)
    out = (
        f"ActiveState={active}\nSubState={sub}\nNRestarts={restarts}\n"
        f"StateChangeTimestampMonotonic={stamp}\n"
    )
    return MagicMock(returncode=0, stdout=out, stderr="")


class TestUnitStarting:
    def _check(self, tmp_path: Path, status: Path, age_s: float, sub="start-pre", restarts=0):
        from genesis.autonomy import watchdog as wd

        checker = _make_checker(tmp_path, status)
        sentinel = WatchdogAction.RESTART
        with (
            patch.object(WatchdogChecker, "_unit_starting", _REAL_UNIT_STARTING),
            patch.object(checker, "_is_bridge_active", return_value=False),
            patch.object(checker, "_bridge_exited_unconfigured", return_value=False),
            patch.object(
                wd.subprocess, "run", return_value=_show("activating", sub, age_s, restarts)
            ),
            patch.object(checker, "_restart_if_allowed", return_value=sentinel) as restart,
        ):
            return checker.check(), restart

    def test_tw1_a_start_in_progress_is_left_to_systemd(self, tmp_path, fresh_status):
        """T-W1: the boot repair runs as the unit's start-pre; restarting it
        would SIGTERM a heal in flight. No failure is recorded."""
        action, restart = self._check(tmp_path, fresh_status, age_s=5)
        assert action is WatchdogAction.SKIP
        restart.assert_not_called()
        state = tmp_path / "watchdog_state.json"
        assert not state.exists() or json.loads(state.read_text())["consecutive_failures"] == 0

    def test_a_start_systemd_already_restarted_falls_through(self, tmp_path, fresh_status):
        """A start step that times out on every try loops through auto-restart
        without reaching `failed`; after systemd's first restart the watchdog
        counts it, so the loop still escalates."""
        action, restart = self._check(tmp_path, fresh_status, age_s=5, restarts=1)
        restart.assert_called_once()
        assert action is WatchdogAction.RESTART

    def test_the_auto_restart_delay_falls_through(self, tmp_path, fresh_status):
        action, restart = self._check(tmp_path, fresh_status, age_s=5, sub="auto-restart")
        restart.assert_called_once()
        assert action is WatchdogAction.RESTART

    def test_tw2_a_start_older_than_its_bound_falls_through(self, tmp_path, fresh_status):
        action, restart = self._check(tmp_path, fresh_status, age_s=400)
        restart.assert_called_once()
        assert action is WatchdogAction.RESTART

    def test_activating_with_show_timeout_is_left_to_systemd(self, tmp_path, fresh_status):
        """When is-active reports activating and systemctl show times out,
        keep the in-progress start undisturbed and record no failure."""
        from genesis.autonomy import watchdog as wd

        checker = _make_checker(tmp_path, fresh_status)

        def run(argv, **kw):
            if "is-active" in argv:
                return MagicMock(returncode=3, stdout="activating\n", stderr="")
            raise subprocess.TimeoutExpired(cmd=argv, timeout=5)

        with (
            patch.object(WatchdogChecker, "_is_bridge_active", _REAL_IS_BRIDGE_ACTIVE),
            patch.object(WatchdogChecker, "_unit_starting", _REAL_UNIT_STARTING),
            patch.object(checker, "_bridge_exited_unconfigured", return_value=False),
            patch.object(wd.subprocess, "run", side_effect=run),
            patch.object(checker, "_restart_if_allowed") as restart,
        ):
            action = checker.check()

        assert action is WatchdogAction.SKIP
        restart.assert_not_called()
        state = tmp_path / "watchdog_state.json"
        assert not state.exists() or json.loads(state.read_text())["consecutive_failures"] == 0

    @pytest.mark.parametrize("active_state", ["inactive", "failed"])
    def test_non_activating_with_show_timeout_falls_through(
        self, tmp_path, fresh_status, active_state
    ):
        """When is-active reports inactive/failed and systemctl show times out,
        check() still falls through to _restart_if_allowed."""
        from genesis.autonomy import watchdog as wd

        checker = _make_checker(tmp_path, fresh_status)

        def run(argv, **kw):
            if "is-active" in argv:
                return MagicMock(returncode=3, stdout=f"{active_state}\n", stderr="")
            raise subprocess.TimeoutExpired(cmd=argv, timeout=5)

        with (
            patch.object(WatchdogChecker, "_is_bridge_active", _REAL_IS_BRIDGE_ACTIVE),
            patch.object(WatchdogChecker, "_unit_starting", _REAL_UNIT_STARTING),
            patch.object(checker, "_bridge_exited_unconfigured", return_value=False),
            patch.object(wd.subprocess, "run", side_effect=run),
            patch.object(
                checker, "_restart_if_allowed", return_value=WatchdogAction.RESTART
            ) as restart,
        ):
            action = checker.check()

        restart.assert_called_once()
        assert action is WatchdogAction.RESTART


class TestRestartVerb:
    @pytest.mark.parametrize(
        ("active", "verb"),
        [
            ("failed", "start"),
            ("inactive", "start"),
            ("activating", "start"),
            ("active", "restart"),
            ("reloading", "restart"),
            ("deactivating", "restart"),
        ],
    )
    def test_tw3_a_unit_not_active_is_started_never_restarted(self, active, verb):
        """T-W3: `start` joins a running start job and never stops it (M6); on a
        failed or inactive unit it does what `restart` would."""
        from genesis.autonomy import watchdog as wd

        calls: list[list[str]] = []

        def run(argv, **kw):
            calls.append(argv)
            if "show" in argv:
                return _show(active, "start-pre" if active == "activating" else "dead", 1)
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch.object(wd.subprocess, "run", side_effect=run),
            patch.object(wd, "_wait_until_active", return_value=True),
        ):
            assert wd.restart_bridge("genesis-server.service") == 0
        acts = [c[2] for c in calls if "show" not in c]
        assert acts == [verb], calls

    @pytest.mark.parametrize(
        ("active", "verb"),
        [
            ("activating", "start"),
            ("inactive", "start"),
            ("failed", "start"),
            ("active", "restart"),
        ],
    )
    def test_show_timeout_falls_back_to_is_active_for_verb(self, active, verb):
        """When systemctl show times out, restart_bridge falls back to is-active
        so an activating/inactive/failed unit is started, never restarted."""
        from genesis.autonomy import watchdog as wd

        calls: list[list[str]] = []

        def run(argv, **kw):
            calls.append(argv)
            if "show" in argv:
                raise subprocess.TimeoutExpired(cmd=argv, timeout=5)
            if "is-active" in argv:
                return MagicMock(returncode=0 if active == "active" else 3, stdout=f"{active}\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch.object(wd.subprocess, "run", side_effect=run),
            patch.object(wd, "_wait_until_active", return_value=True),
        ):
            assert wd.restart_bridge("genesis-server.service") == 0
        acts = [c[2] for c in calls if c[2] not in ("show", "is-active")]
        assert acts == [verb], calls


def _user_bus() -> dict[str, str]:
    import os

    run = f"/run/user/{os.getuid()}"
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", run)
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={run}/bus")
    return env


# Both markers: the live fence lets a user_manager test run only the real
# systemd-run, and its systemctl stub answers "nothing reachable", so the
# state poll and restart_bridge itself need real_tool("systemctl").
@pytest.mark.user_manager  # runs a real transient unit with a start step
@pytest.mark.real_tool("systemctl")
def test_tw4_a_real_start_step_is_never_sigtermed(tmp_path, monkeypatch):
    """T-W4: restart_bridge on a unit whose ExecStartPre is running sends it no
    SIGTERM; a plain `systemctl restart` (the control) does."""
    import shutil
    import uuid

    from genesis.autonomy import watchdog as wd

    if not all(shutil.which(tool) for tool in ("systemd-run", "systemctl")):
        pytest.skip("no systemd tooling: T-W3 covers the verb")
    env = _user_bus()
    for probe in (
        ["systemctl", "--user", "show-environment"],
        ["systemd-run", "--user", "-p", "MemoryMax=1G", "--wait", "--collect", "-q", "true"],
    ):
        if subprocess.run(probe, capture_output=True, timeout=60, env=env).returncode:
            pytest.skip("no user systemd manager to run a transient unit")
    monkeypatch.setattr(wd, "systemctl_env", lambda: env)

    def case(name, act) -> str:
        trap = tmp_path / f"trap-{name}"
        trap.touch()
        ready = tmp_path / f"ready-{name}"
        unit = f"tw4-probe-{uuid.uuid4().hex[:12]}.service"
        # The shell marks itself ready once its trap is installed: systemd reports
        # start-pre as soon as it forks, before the trap exists (#4726).
        pre = (
            f"/bin/sh -c 'trap \"echo TERM >> {trap}; exit 1\" TERM; touch {ready}; "
            "sleep 6 & wait'"
        )
        subprocess.run(
            ["systemd-run", "--user", "--no-block", f"--unit={unit}", "-p", "MemoryMax=1G",
             "-p", f"ExecStartPre={pre}", "sleep", "60"],
            check=True, capture_output=True, env=env, timeout=30,
        )
        try:
            end = time.monotonic() + 10
            show = ["systemctl", "--user", "show", unit, "-p", "ActiveState", "-p", "SubState"]
            while "start-pre" not in (seen := subprocess.run(
                show, capture_output=True, text=True, env=env, timeout=10
            ).stdout) or not ready.exists():
                assert time.monotonic() < end, (
                    f"start-pre with its trap set never seen: {seen!r}, ready={ready.exists()}"
                )
                time.sleep(0.1)
            act(unit)
            return trap.read_text()
        finally:
            for verb in ("stop", "reset-failed"):
                subprocess.run(["systemctl", "--user", verb, unit], capture_output=True,
                               env=env, timeout=30)

    assert case("watchdog", lambda u: wd.restart_bridge(u, timeout_s=30)) == ""
    control = case("control", lambda u: subprocess.run(
        ["systemctl", "--user", "restart", u], capture_output=True, env=env, timeout=30))
    assert control == "TERM\n", "the control must see the SIGTERM, or the probe proves nothing"


class TestWatchdogRunnerActivatingTimeout:
    """End-to-end watchdog_runner.main() regression tests for #5078."""

    def _run_main(self, tmp_path: Path, status: Path, run_fn):
        from genesis.autonomy import watchdog as wd
        from genesis.autonomy import watchdog_runner

        checker = _make_checker(tmp_path, status, config_validation=False)
        with (
            patch.object(wd.WatchdogChecker, "from_yaml", return_value=checker),
            patch.object(wd.WatchdogChecker, "_is_bridge_active", _REAL_IS_BRIDGE_ACTIVE),
            patch.object(wd.WatchdogChecker, "_unit_starting", _REAL_UNIT_STARTING),
            patch.object(wd.subprocess, "run", side_effect=run_fn),
            patch.object(wd, "_wait_until_active", return_value=True),
        ):
            return watchdog_runner.main()

    def test_activating_with_both_show_timeouts_never_restarts(self, tmp_path, fresh_status):
        calls: list[list[str]] = []

        def run(argv, **kw):
            calls.append(argv)
            if "is-active" in argv:
                return MagicMock(returncode=3, stdout="activating\n", stderr="")
            if "show" in argv:
                raise subprocess.TimeoutExpired(cmd=argv, timeout=5)
            return MagicMock(returncode=0, stdout="", stderr="")

        rc = self._run_main(tmp_path, fresh_status, run)
        assert rc == 0
        verbs = [c[2] for c in calls if c[2] not in ("is-active", "show")]
        assert verbs == []
        state = tmp_path / "watchdog_state.json"
        assert not state.exists() or json.loads(state.read_text())["consecutive_failures"] == 0

    def test_activating_with_nrestarts_1_records_failure_and_starts(self, tmp_path, fresh_status):
        calls: list[list[str]] = []

        def run(argv, **kw):
            calls.append(argv)
            if "is-active" in argv:
                return MagicMock(returncode=3, stdout="activating\n", stderr="")
            if "show" in argv:
                return _show("activating", "start-pre", 5, restarts=1)
            return MagicMock(returncode=0, stdout="", stderr="")

        rc = self._run_main(tmp_path, fresh_status, run)
        assert rc == 0
        verbs = [c[2] for c in calls if c[2] not in ("is-active", "show")]
        assert verbs == ["start"]
        state = json.loads((tmp_path / "watchdog_state.json").read_text())
        assert state["consecutive_failures"] == 1

    def test_inactive_with_show_timeout_records_failure_and_starts(self, tmp_path, fresh_status):
        calls: list[list[str]] = []

        def run(argv, **kw):
            calls.append(argv)
            if "is-active" in argv:
                return MagicMock(returncode=3, stdout="inactive\n", stderr="")
            if "show" in argv:
                raise subprocess.TimeoutExpired(cmd=argv, timeout=5)
            return MagicMock(returncode=0, stdout="", stderr="")

        rc = self._run_main(tmp_path, fresh_status, run)
        assert rc == 0
        verbs = [c[2] for c in calls if c[2] not in ("is-active", "show")]
        assert verbs == ["start"]
        state = json.loads((tmp_path / "watchdog_state.json").read_text())
        assert state["consecutive_failures"] == 1

    def test_active_stale_status_records_failure_and_restarts(self, tmp_path, stale_status):
        calls: list[list[str]] = []

        def run(argv, **kw):
            calls.append(argv)
            if "is-active" in argv:
                return MagicMock(returncode=0, stdout="active\n", stderr="")
            if "show" in argv:
                return _show("active", "running", 400, restarts=0)
            return MagicMock(returncode=0, stdout="", stderr="")

        rc = self._run_main(tmp_path, stale_status, run)
        assert rc == 0
        verbs = [c[2] for c in calls if c[2] not in ("is-active", "show")]
        assert verbs == ["restart"]
        state = json.loads((tmp_path / "watchdog_state.json").read_text())
        assert state["consecutive_failures"] == 1

    def test_activating_with_expired_unverified_bound_falls_through_to_recovery(
        self, tmp_path, monkeypatch
    ):
        from genesis.autonomy.watchdog import (
            _STARTING_BOUND_S,
            WatchdogAction,
            WatchdogChecker,
        )

        checker = _make_checker(tmp_path, tmp_path / "status.json")
        checker._save_state({"unverified_activating_since": time.time() - _STARTING_BOUND_S - 5})
        monkeypatch.setattr(WatchdogChecker, "_unit_starting", _REAL_UNIT_STARTING)
        monkeypatch.setattr(
            checker,
            "_is_bridge_active",
            lambda: setattr(checker, "_last_active_state", "activating") or False,
        )
        monkeypatch.setattr("genesis.autonomy.watchdog._unit_state", lambda _svc: None)

        action = checker.check()
        assert action == WatchdogAction.RESTART
        state = checker._load_state()
        assert state["consecutive_failures"] == 1



# ── #5988: a boot still advancing its integrity check is not restarted ────────
class TestStartupProgress:
    @staticmethod
    def _record(started_ago_s: float = 60.0) -> dict:
        return {
            "invocation_id": "inv-now", "pid": 1, "phase": "db_integrity_check",
            "started_at": time.time() - started_ago_s, "updated_at": time.time(),
            "updated_mono": time.monotonic(), "steps": 900,
        }

    def _check(self, tmp_path, status, record, uptime=1200.0):
        checker = _make_checker(tmp_path, status)
        with (
            patch.object(WatchdogChecker, "_startup_progress", return_value=record),
            patch.object(WatchdogChecker, "_service_uptime_s", return_value=uptime),
        ):
            return checker, checker.check()

    def test_a_progressing_boot_is_skipped_without_spending_grace(self, tmp_path, stale_status):
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps({"consecutive_failures": 2, "bootstrap_grace_skips": 1}))
        _, action = self._check(tmp_path, stale_status, self._record())
        assert action is WatchdogAction.SKIP
        state = json.loads(state_file.read_text())
        assert (state["consecutive_failures"], state["bootstrap_grace_skips"]) == (2, 1)

    def test_no_record_restarts_as_today(self, tmp_path, stale_status):
        _, action = self._check(tmp_path, stale_status, None)
        assert action is WatchdogAction.RESTART

    def test_a_young_boot_without_a_record_still_uses_the_grace(self, tmp_path, stale_status):
        checker, action = self._check(tmp_path, stale_status, None, uptime=49.0)
        assert action is WatchdogAction.SKIP
        assert checker._load_state()["bootstrap_grace_skips"] == 1

    def test_a_check_past_two_hours_alerts_once(self, tmp_path, stale_status):
        with patch("genesis.guardian.alert.queue.enqueue_alert", return_value=True) as alert:
            for _ in range(3):
                _, action = self._check(tmp_path, stale_status, self._record(7300.0))
                assert action is WatchdogAction.SKIP
        assert alert.call_count == 1
        assert "2 h" in alert.call_args.kwargs["title"]

    def test_a_lost_alert_is_retried_next_tick(self, tmp_path, stale_status):
        """enqueue_alert reports a failed write as False, not an exception: the
        invocation must not be marked alerted, or its only warning is lost."""
        with (
            patch("genesis.guardian.alert.queue.enqueue_alert", return_value=False) as alert,
            patch("genesis.guardian.alert.queue.list_queued", return_value=[]),
            patch("genesis.env.alert_queue_root", return_value=tmp_path / "queue"),
        ):
            checker, _ = self._check(tmp_path, stale_status, self._record(7300.0))
            assert "startup_progress_alerted" not in checker._load_state()
            self._check(tmp_path, stale_status, self._record(7300.0))
        assert alert.call_count == 2

    def test_an_alert_already_queued_counts_as_sent(self, tmp_path, stale_status):
        """The whole queue is read, not the first 200 entries a dedupe scan
        stops at: a long backlog must not hide the queued alert."""
        backlog = [(Path(f"{i}.json"), {"dedupe_key": f"other:{i}"}) for i in range(250)]
        queued = [*backlog, (Path("q.json"), {"dedupe_key": "watchdog:slow-startup"})]
        with (
            patch("genesis.guardian.alert.queue.enqueue_alert", return_value=False) as alert,
            patch("genesis.guardian.alert.queue.list_queued", return_value=queued),
            patch("genesis.env.alert_queue_root", return_value=tmp_path / "queue"),
        ):
            for _ in range(2):
                self._check(tmp_path, stale_status, self._record(7300.0))
        assert alert.call_count == 1

    def test_a_short_check_never_alerts(self, tmp_path, stale_status):
        with patch("genesis.guardian.alert.queue.enqueue_alert", return_value=True) as alert:
            self._check(tmp_path, stale_status, self._record(600.0))
        alert.assert_not_called()

    # The real reader: the unit's NRestarts and InvocationID decide.
    @pytest.mark.parametrize(
        ("restarts", "invocation", "age_s", "main_pid", "live"),
        [
            ("0", "inv-now", 5.0, "1", True),
            ("1", "inv-now", 5.0, "1", False),   # systemd restarted it: a crash loop
            ("0", "inv-old", 5.0, "1", False),   # another activation's record
            ("0", "inv-now", 400.0, "1", False), # stalled: no progress within F
            ("0", "inv-now", 5.0, "77", False),  # a child that inherited INVOCATION_ID
            ("0", "inv-now", 5.0, "0", False),   # no main process: the server is gone
            ("0", "inv-now", 5.0, "", False),    # unreadable
        ],
    )
    def test_the_reader_binds_to_the_current_first_invocation(
        self, tmp_path, monkeypatch, restarts, invocation, age_s, main_pid, live
    ):
        from genesis.autonomy import watchdog as wd

        monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
        rec = self._record()
        rec["updated_mono"] = time.monotonic() - age_s
        (tmp_path / "startup_progress.json").write_text(json.dumps(rec))
        unit = {
            "ActiveState": "active", "NRestarts": restarts,
            "InvocationID": invocation, "MainPID": main_pid,
        }
        monkeypatch.setattr(wd, "_unit_state", lambda _svc: unit)
        checker = WatchdogChecker(state_file=str(tmp_path / "s.json"))
        assert (_REAL_STARTUP_PROGRESS(checker) is not None) is live

    def test_unit_state_reads_the_invocation_id(self, monkeypatch):
        from genesis.autonomy import watchdog as wd

        calls = []

        def fake_run(argv, **_kw):
            calls.append(argv)
            return MagicMock(
                returncode=0, stdout="NRestarts=0\nInvocationID=abc\nMainPID=42\n"
            )

        monkeypatch.setattr(wd.subprocess, "run", fake_run)
        assert wd._unit_state("genesis-server")["InvocationID"] == "abc"
        assert "InvocationID" in calls[0] and "MainPID" in calls[0]


class TestStartupProgressZombieBranch:
    """#5988 N2: a fresh status.json from the PREVIOUS process carries dead
    scheduler heartbeats; a first boot still advancing its startup is not a
    zombie, so the zombie branch applies the same progress rule."""

    def test_a_live_record_skips_without_spending_grace(self, tmp_path):
        state_file = tmp_path / "watchdog_state.json"
        state_file.write_text(json.dumps({"bootstrap_grace_skips": 1}))
        checker = _make_checker(tmp_path, _zombie_file(tmp_path))
        record = TestStartupProgress._record()
        with patch.object(WatchdogChecker, "_startup_progress", return_value=record):
            assert checker.check() is WatchdogAction.SKIP
        assert json.loads(state_file.read_text())["bootstrap_grace_skips"] == 1

    def test_no_record_restarts_as_today(self, tmp_path):
        checker = _make_checker(tmp_path, _zombie_file(tmp_path))
        assert checker.check() is WatchdogAction.RESTART

    def test_a_systemd_restarted_unit_restarts_as_today(self, tmp_path, monkeypatch):
        from genesis.autonomy import watchdog as wd

        monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
        rec = TestStartupProgress._record()
        (tmp_path / "startup_progress.json").write_text(json.dumps(rec))
        unit = {"NRestarts": "1", "InvocationID": "inv-now", "MainPID": "1"}
        monkeypatch.setattr(wd, "_unit_state", lambda _svc: unit)
        checker = _make_checker(tmp_path, _zombie_file(tmp_path))
        with patch.object(WatchdogChecker, "_startup_progress", _REAL_STARTUP_PROGRESS):
            assert checker.check() is WatchdogAction.RESTART


class TestDeferredDbCheck:
    """The database check a boot after a clean stop deferred runs as its own unit
    (genesis.db.background_check): one advisory alert per run past 2 h."""

    # A fixed monotonic clock: the runs' ages never depend on the uptime of the
    # machine the suite runs on (a fresh CI runner's clock is below 2 h).
    _NOW = 10_000_000.0

    @pytest.fixture(autouse=True)
    def _fixed_clock(self, monkeypatch, tmp_path):
        import genesis.autonomy.watchdog as wd

        monkeypatch.setattr(wd.time, "monotonic", lambda: self._NOW)
        monkeypatch.setenv("GENESIS_DB_PATH", str(tmp_path / "genesis.db"))

    @classmethod
    def _units(cls, active_for_s: float | None, invocation: str = "inv-db-1"):
        def unit_state(service):
            if service != "genesis-db-integrity-check.service":
                return None
            if active_for_s is None:
                return {"ActiveState": "inactive", "InvocationID": ""}
            since_us = int((cls._NOW - active_for_s) * 1e6)
            return {
                "ActiveState": "active",
                "StateChangeTimestampMonotonic": str(since_us),
                "InvocationID": invocation,
            }
        return unit_state

    def _tick(self, tmp_path, fresh_status, units):
        checker = _make_checker(tmp_path, fresh_status)
        with patch("genesis.autonomy.watchdog._unit_state", units):
            checker._check_deferred_db_check()
        return checker

    def test_a_check_past_two_hours_alerts_once_per_run(self, tmp_path, fresh_status):
        with patch("genesis.guardian.alert.queue.enqueue_alert", return_value=True) as alert:
            for _ in range(3):
                self._tick(tmp_path, fresh_status, self._units(7300.0))
            assert alert.call_count == 1
            assert "2 h" in alert.call_args.kwargs["title"]
            assert alert.call_args.kwargs["dedupe_key"] == "watchdog:slow-db-check:inv-db-1"
            # A later run of the unit is a new invocation: it may alert again.
            self._tick(tmp_path, fresh_status, self._units(7300.0, invocation="inv-db-2"))
            assert alert.call_count == 2

    def test_two_runs_past_two_hours_queue_two_alerts(self, tmp_path, fresh_status):
        """The real queue: the first run's alert, still undrained, must not
        swallow the second run's."""
        from genesis.guardian.alert import queue as alert_queue

        root = tmp_path / "queue"
        with (
            patch("genesis.env.alert_queue_root", return_value=root),
            patch("genesis.guardian.alert.queue.enqueue_alert", _REAL_ENQUEUE_ALERT),
        ):
            self._tick(tmp_path, fresh_status, self._units(7300.0, invocation="inv-db-1"))
            self._tick(tmp_path, fresh_status, self._units(7300.0, invocation="inv-db-2"))
        keys = sorted(e.get("dedupe_key") for _p, e in alert_queue.list_queued(root))
        assert keys == ["watchdog:slow-db-check:inv-db-1", "watchdog:slow-db-check:inv-db-2"]

    @pytest.mark.parametrize("active_for", [None, 600.0, 7100.0])
    def test_no_alert_otherwise(self, tmp_path, fresh_status, active_for):
        with patch("genesis.guardian.alert.queue.enqueue_alert", return_value=True) as alert:
            self._tick(tmp_path, fresh_status, self._units(active_for))
        alert.assert_not_called()

    def test_a_lost_alert_is_retried_next_tick(self, tmp_path, fresh_status):
        with (
            patch("genesis.guardian.alert.queue.enqueue_alert", return_value=False) as alert,
            patch("genesis.guardian.alert.queue.list_queued", return_value=[]),
            patch("genesis.env.alert_queue_root", return_value=tmp_path / "queue"),
        ):
            checker = self._tick(tmp_path, fresh_status, self._units(7300.0))
            assert "db_check_alerted" not in checker._load_state()
            self._tick(tmp_path, fresh_status, self._units(7300.0))
        assert alert.call_count == 2

    def test_healthy_ticks_alert_once_per_run(self, tmp_path, fresh_status):
        """The check runs while the server is healthy: the full reset on a
        healthy tick must not erase the once-per-run key."""
        checker = _make_checker(tmp_path, fresh_status)
        with (
            patch("genesis.autonomy.watchdog._unit_state", self._units(7300.0)),
            patch("genesis.guardian.alert.queue.enqueue_alert", return_value=True) as alert,
        ):
            for _ in range(3):
                assert checker.check() is WatchdogAction.SKIP  # healthy
        assert alert.call_count == 1

    def test_the_alert_names_the_last_passing_check(self, tmp_path, fresh_status, monkeypatch):
        record = tmp_path / "last_ok.json"
        monkeypatch.setattr("genesis.db.integrity.last_ok_path", lambda: record)
        this_db = str((tmp_path / "genesis.db").resolve())
        with patch("genesis.guardian.alert.queue.enqueue_alert", return_value=True) as alert:
            self._tick(tmp_path, fresh_status, self._units(7300.0))
            assert "No passing check of this database is on record." in (
                alert.call_args.kwargs["body"]
            )
            record.write_text(json.dumps({
                "at": "2026-12-26T10:00:00+00:00", "source": "backup", "db_path": this_db,
            }))
            self._tick(tmp_path, fresh_status, self._units(7300.0, invocation="inv-db-9"))
            assert "2026-12-26T10:00:00+00:00 (backup)" in alert.call_args.kwargs["body"]

    def test_a_pass_of_another_database_is_not_named(self, tmp_path, fresh_status, monkeypatch):
        record = tmp_path / "last_ok.json"
        monkeypatch.setattr("genesis.db.integrity.last_ok_path", lambda: record)
        record.write_text(json.dumps({
            "at": "2026-12-26T10:00:00+00:00",
            "source": "backup",
            "db_path": str(tmp_path / "other" / "genesis.db"),
        }))
        with patch("genesis.guardian.alert.queue.enqueue_alert", return_value=True) as alert:
            self._tick(tmp_path, fresh_status, self._units(7300.0))
        body = alert.call_args.kwargs["body"]
        assert "2026-12-26T10:00:00+00:00" not in body
        assert "No passing check of this database is on record." in body

    def test_unreadable_systemd_never_raises(self, tmp_path, fresh_status):
        def broken(service):
            raise RuntimeError("bus gone")

        self._tick(tmp_path, fresh_status, broken)

    def test_it_runs_even_while_the_server_is_down(self, tmp_path, fresh_status):
        checker = _make_checker(tmp_path, fresh_status)
        with (
            patch.object(WatchdogChecker, "_is_bridge_active", return_value=False),
            patch.object(WatchdogChecker, "_check_deferred_db_check") as probe,
            patch.object(WatchdogChecker, "_restart_if_allowed", return_value=WatchdogAction.SKIP),
        ):
            checker.check()
        probe.assert_called_once()
