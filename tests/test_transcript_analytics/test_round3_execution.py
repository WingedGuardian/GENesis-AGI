"""Ownership, installed-state and conditional-derive regression contracts."""

import contextlib
import fcntl
import os
import signal
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from genesis.hostmetrics import run
from genesis.transcript_analytics import cli, config, derive, store


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_pending_signal_reaches_group_on_bind(monkeypatch, sig):
    sent, scopes = [], []
    monkeypatch.setattr(run, "kill_group", lambda pid, s: sent.append((pid, s)))
    monkeypatch.setattr(run, "_signal_scope", lambda unit, sig: scopes.append(unit) or True)
    monkeypatch.setattr(run, "_scope_quiescent", lambda unit: True)
    real_waitid = os.waitid
    monkeypatch.setattr(run.os, "waitid", lambda kind, pid, flags: object() if pid == 4242 else real_waitid(kind, pid, flags))
    monkeypatch.setattr(run.os, "waitpid", lambda pid, flags: (pid, 0))
    proc = Mock(pid=4242, returncode=None)
    with run.OwnedProcess() as owned:
        os.kill(os.getpid(), sig)
        owned.bind(proc, "genesis-job-example-1")
        owned.wait()
    assert sent == [(4242, signal.SIGTERM)]
    assert scopes == []  # A requested name without registration is not authority.


def test_reaped_group_never_receives_later_signal(monkeypatch):
    sent = []
    real_waitid = os.waitid
    monkeypatch.setattr(run.os, "waitid", lambda kind, pid, flags: object() if pid == 4242 else real_waitid(kind, pid, flags))
    monkeypatch.setattr(run.os, "waitpid", lambda pid, flags: (pid, 0))
    monkeypatch.setattr(run, "kill_group", lambda *args: sent.append(args))
    with run.OwnedProcess() as owned:
        owned.bind(Mock(pid=4242, returncode=0))
        owned.wait()
        owned.stop()
    assert sent == []


def test_handler_restored_after_spawn_failure():
    previous = signal.getsignal(signal.SIGTERM)
    with pytest.raises(FileNotFoundError), run.OwnedProcess():
        raise FileNotFoundError("synthetic failed spawn")
    assert signal.getsignal(signal.SIGTERM) == previous


def test_if_stale_checks_under_writer_lock(tmp_path, monkeypatch):
    lock = tmp_path / "writer.lock"
    data = tmp_path / "data"
    derive.build(data, lock_path=lock)
    original_signature = store.inputs_signature
    selections = []

    def signature(data, *, selection=None):
        # The staleness predicate must only be reached after exclusive writer admission.
        with lock.open("a") as probe, pytest.raises(BlockingIOError):
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        selections.append(selection)
        return original_signature(data, selection=selection)

    monkeypatch.setattr(store, "inputs_signature", signature)
    with lock.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(store.Busy):
            derive.build(data, lock_path=lock, if_stale=True)
    assert selections == []
    assert derive.build(data, lock_path=lock, if_stale=True) == {
        "derived": "current; nothing to do"
    }
    assert selections and all(selection is not None for selection in selections)


def test_private_opt_in_cannot_resurrect_missing_install(tmp_path, monkeypatch):
    from genesis import _config_overlay

    base = tmp_path / "transcript_analytics.yaml"
    monkeypatch.setattr(config, "_base_path", lambda: base)
    monkeypatch.setattr(_config_overlay, "_user_config_dir", lambda: tmp_path)
    base.with_suffix(".local.yaml").write_text("enabled: true\n")
    with pytest.raises(config.NotInstalled):
        config.load()
    assert cli.main(["status"]) == 0
    assert cli.main(["ingest"]) == 69


def test_display_values_and_column_names_escape_controls(monkeypatch, capsys):
    from genesis.transcript_analytics import query

    monkeypatch.setattr(
        query, "_query", lambda *a, **k: (["col\x1b[2J"], [("x\r\x1b[31m\u202e",)], 1)
    )
    args = Mock(csv=False, max_rows=10, cell_width=120)
    assert cli.cmd_sql(args) == 0
    output = capsys.readouterr().out
    assert "\x1b" not in output and "\r" not in output and "\u202e" not in output
    assert r"\u001b" in output and r"\r" in output and r"\u202e" in output


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_launch_signal_reaps_real_worker_group(tmp_path, sig):
    """Exercise the actual analytics launcher and supervisor, without systemd."""
    worker = (
        "import os,time; fd=int(os.environ['GENESIS_TRANSCRIPT_RESOURCE_READY_FD']); "
        "os.write(fd,b'1'); os.close(fd); print(os.getpid(),flush=True); time.sleep(60)"
    )
    script = f'''
import sys
from genesis.hostmetrics import run
from genesis.transcript_analytics import resources
run.scope_argv = lambda *a: ['/usr/bin/env', '--', sys.executable, '-c', {worker!r}]
run._signal_scope = lambda *a: True
run._scope_quiescent = lambda *a: True
with open({str(tmp_path / 'lease')!r}, 'a') as lease:
    raise SystemExit(resources._launch([], 1024, 25, lease))
'''
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}
    proc = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=env)
    child = None
    try:
        import select

        assert select.select([proc.stdout], [], [], 15)[0], "worker never started"
        child = int(proc.stdout.readline())
        proc.send_signal(sig)
        _, stderr = proc.communicate(timeout=15)
        assert proc.returncode == 128 + sig, stderr
        with pytest.raises(ProcessLookupError):
            os.kill(child, 0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if child is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child, signal.SIGKILL)


_SPILL_WORKER = """
import os, signal, sys, time
fd = int(os.environ['GENESIS_TRANSCRIPT_RESOURCE_READY_FD'])
os.write(fd, b'1')
os.close(fd)
private = os.path.join(os.environ['GENESIS_TRANSCRIPT_SPILL_DIR'], 'private-w')
os.mkdir(private, 0o700)
with open(os.path.join(private, 'duckdb_temp_storage_S32K-0.tmp'), 'wb') as f:
    f.write(b'x' * 4096)
print(os.getpid(), flush=True)
if sys.argv[1] == 'kill':
    os.kill(os.getpid(), signal.SIGKILL)
if sys.argv[1] == 'exit':
    raise SystemExit(0)
time.sleep(30)
"""


def _spill_launcher(tmp_path, mode):
    """The real `_launch` in a subprocess, whose worker writes into its run folder."""
    spill_root = tmp_path / "spill"
    script = f'''
import sys
from genesis.hostmetrics import run
from genesis.transcript_analytics import resources, spill
def _never(): raise AssertionError("the launcher never sweeps")
spill.sweep = _never
run.scope_argv = lambda *a: ['/usr/bin/env', '--', sys.executable, '-c', {_SPILL_WORKER!r}, {mode!r}]
run._signal_scope = lambda *a: True
run._scope_quiescent = lambda *a: True
with open({str(tmp_path / 'lease')!r}, 'a') as lease:
    raise SystemExit(resources._launch([], 1024, 25, lease))
'''
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
           "TA_DUCKDB_TMP": str(spill_root)}
    env.pop("GENESIS_TRANSCRIPT_SPILL_DIR", None)
    proc = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=env)
    return proc, spill_root / "ta-runs"


def _worker_pid(proc):
    import select

    assert select.select([proc.stdout], [], [], 15)[0], "worker never started"
    pid = int(proc.stdout.readline())
    assert pid > 1  # killpg(1) would signal every process
    return pid


def _gone(pid):
    """Exited: no process, or a zombie (which has already closed its files)."""
    try:
        stat_line = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return True
    return stat_line.rsplit(")", 1)[1].split()[0] == "Z"


@pytest.mark.parametrize("how", ["kill", "exit", signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_launch_removes_its_run_spill_folder_however_the_run_ends(tmp_path, how):
    """Rework acceptance PR2-1: the launcher, not a sweep, removes the folder."""
    mode = how if isinstance(how, str) else "sleep"
    proc, runs = _spill_launcher(tmp_path, mode)
    child = None
    try:
        child = _worker_pid(proc)
        if not isinstance(how, str):
            proc.send_signal(how)
        _, stderr = proc.communicate(timeout=15)
        expected = {"kill": 128 + signal.SIGKILL, "exit": 0}[how] if isinstance(how, str) else 128 + how
        assert proc.returncode == expected, stderr
        assert "left for a later sweep" not in stderr
        assert list(runs.iterdir()) == []
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if child is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child, signal.SIGKILL)


def test_a_live_runs_folder_is_never_swept(tmp_path, monkeypatch):
    """Rework acceptance PR2-2 (a) and (b): the worker's inherited lock keeps its
    folder, even after its launcher is SIGKILLed; once it dies, a sweep removes it.

    Bounded for CI: the worker sleeps at most 30 s and every wait has a 15 s cap."""
    import time

    from genesis.transcript_analytics import spill

    monkeypatch.setenv("TA_DUCKDB_TMP", str(tmp_path / "spill"))
    monkeypatch.delenv("GENESIS_TRANSCRIPT_SPILL_DIR", raising=False)
    monkeypatch.setattr(spill, "_SWEEP_PAUSE_S", 0)
    proc, runs = _spill_launcher(tmp_path, "sleep")
    child = None
    try:
        child = _worker_pid(proc)
        (folder,) = runs.glob("run-*")
        spilled = folder / "private-w" / "duckdb_temp_storage_S32K-0.tmp"
        assert spill.sweep() == 0  # (a) the run is live
        assert spilled.exists()
        proc.kill()  # (b) the launcher dies; nothing runs in it
        proc.wait(timeout=15)
        assert not _gone(child)
        assert spill.sweep() == 0
        assert spilled.exists()
        os.killpg(child, signal.SIGKILL)
        deadline = time.monotonic() + 15
        while not _gone(child):
            assert time.monotonic() < deadline, "worker survived SIGKILL"
            time.sleep(0.05)
        assert spill.sweep() == 1
        assert list(runs.iterdir()) == []
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if child is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child, signal.SIGKILL)


@pytest.mark.parametrize("key", ["projects_dir", "data_dir"])
@pytest.mark.parametrize("value", [None, False, 1, [], {}, "", "bad\0path"])
def test_persistent_paths_reject_invalid_types(key, value):
    from genesis.transcript_analytics.config import from_values

    with pytest.raises(ValueError):
        from_values({key: value})
