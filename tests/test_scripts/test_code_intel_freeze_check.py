"""Exercise the real freeze lock descriptors with a scratch state directory."""

import fcntl
import hashlib
import os
import subprocess
import time
from pathlib import Path

import pytest

from tests.test_scripts.test_code_intel_freeze import _disarm

ROOT = Path(__file__).resolve().parents[2]
INVOCATION = "b" * 32


@pytest.mark.parametrize("mode", ["held", "foreign", "rollover", "different", "timer", "writer"])
def test_freeze_preflight(tmp_path, monkeypatch, mode):
    from scripts import code_intel_freeze_check as check

    repo = tmp_path / "repo\n"
    repo.mkdir()
    state = tmp_path / "state"
    locks = state / "locks"
    locks.mkdir(parents=True)
    runner = locks / "code-intel-runner.lock"
    digest = hashlib.sha1(os.fsencode(repo), usedforsecurity=False).hexdigest()[:16]
    physical = locks / f"code-intel-{digest}.lock"
    monkeypatch.setenv("GENESIS_HOME", str(state))
    with runner.open("a") as foreign, (tmp_path / "freeze.log").open("w+") as log:
        if mode == "foreign":
            fcntl.flock(foreign, fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = subprocess.Popen(
            ["bash", str(ROOT / "scripts/code_intel_freeze.sh"), str(repo)],
            env=dict(os.environ, INVOCATION_ID=INVOCATION),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            marker = "waiting for in-flight" if mode == "foreign" else "ARMED"
            deadline = time.monotonic() + 10
            while marker not in Path(log.name).read_text():
                assert proc.poll() is None
                assert time.monotonic() < deadline
                time.sleep(0.01)

            group = next(line[3:] for line in Path(f"/proc/{proc.pid}/cgroup").read_text().splitlines()
                         if line.startswith("0::"))
            samples = 0

            def show(unit, *fields):
                nonlocal samples
                if unit == check.TIMER:
                    return {"LoadState": "loaded", "ActiveState": "active" if mode == "timer" else "inactive"}
                assert unit == check.FREEZE
                assert set(fields) == {"LoadState", "ActiveState", "SubState", "MainPID",
                                       "InvocationID", "ControlGroup"}
                samples += 1
                return dict(LoadState="loaded", ActiveState="active", SubState="running",
                            MainPID=str(proc.pid), ControlGroup=group,
                            InvocationID="c" * 32 if mode == "rollover" and samples > 1 else INVOCATION)

            def require_quiescent(unit):
                assert unit == check.RUNNER
                if mode == "writer":
                    raise ValueError("runner active")

            monkeypatch.setattr(check, "show", show)
            monkeypatch.setattr(check, "require_quiescent", require_quiescent)
            monkeypatch.setattr(check, "require_no_batch", lambda: None)
            expected = "a" * 32 if mode == "different" else INVOCATION
            if mode == "held":
                assert check.verify(repo, expected)["invocation_id"] == INVOCATION
            else:
                reasons = {"foreign": "does not own", "rollover": "reported invocation",
                           "different": "differs from", "timer": "timer must", "writer": "runner active"}
                with pytest.raises(ValueError, match=reasons[mode]):
                    check.verify(repo, expected)
            assert physical.is_file() and runner.is_file()
            assert proc.poll() is None
        finally:
            # Release a foreign blocker before stopping the shell waiting in flock.
            fcntl.flock(foreign, fcntl.LOCK_UN)
            _disarm(proc)


def test_contender_proves_release(tmp_path):
    from scripts import code_intel_freeze_check as check

    lock = tmp_path / "lock"
    lock.touch()
    with lock.open("rb") as stream, pytest.raises(ValueError, match="contender acquired"):
        check.require_busy(stream.fileno())
