"""A server stop is bounded after shutdown and leaves a record of how it ended (#6291).

The exit watchdog ends a process still held by a leftover thread 15 s after the
runtime has shut down, and names the thread. The run record
(``runtime/stop_record.py``) lets the next boot record in ``job_health`` whether
the previous stop finished, was cut off, or never began (a crash).

The watchdog cases run in a child process: the watchdog ends its process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import genesis
from genesis.runtime import stop_record
from genesis.util import exit_watchdog

_SRC = str(Path(genesis.__file__).resolve().parents[1])

# A stand-in for `genesis serve`: main() with the lock, the adapter and the
# clean-stop writer replaced, the watchdog bound shortened, and the run record
# pointed at a scratch directory. ``HOLD`` picks what is still running after
# the adapter has shut down.
_CHILD = textwrap.dedent(
    """
    import asyncio, concurrent.futures, contextlib, os, sys, threading, time
    from pathlib import Path

    import genesis.__main__ as entry
    from genesis.db import clean_stop
    from genesis.hosting import standalone
    from genesis.runtime import stop_record

    home = Path(os.environ["SCRATCH"])
    hold = os.environ["HOLD"]
    record_delay = float(os.environ.get("RECORD_DELAY", "0"))
    clean_stop.path = lambda: home / "db_clean_stop.json"
    stop_record.is_server = lambda: True
    entry._EXIT_WATCHDOG_S = float(os.environ.get("BOUND", "0.5"))
    entry._instrument_exit_tail = lambda: None
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="held")

    def _linger():
        time.sleep(30)

    class Adapter:
        def __init__(self, **kw):
            self._shutdown_event = asyncio.Event()
            self._runtime = type(
                "RT", (), {"_db_closed_ok": True, "awareness_loop": None, "is_bootstrapped": False},
            )()

        async def bootstrap(self):
            pass

        async def serve(self):
            pass

        async def shutdown(self):
            if hold == "default":
                # The real failure: a to_thread job cancelled while it runs.
                task = asyncio.ensure_future(asyncio.to_thread(_linger))
                await asyncio.sleep(0.05)
                task.cancel()
            elif hold == "other":
                # Joined only at interpreter exit, after main has finished.
                pool.submit(_linger)
            elif hold == "kill":
                # systemd's SIGKILL at its stop limit, during shutdown.
                import signal
                os.kill(os.getpid(), signal.SIGKILL)

    standalone.StandaloneAdapter = Adapter
    import genesis.runtime.init.secrets as secrets
    secrets.unloadable_secrets_file = lambda: None

    def record(rt):
        if os.environ.get("RECORD_RAISE"):
            raise RuntimeError("clean-stop write failed")
        with open(home / "clean_stop_writes", "a") as f:
            f.write("x")
        time.sleep(record_delay)
        return True

    entry._record_clean_stop = record
    import genesis.util.process_lock as pl
    pl.ProcessLock = lambda name: contextlib.nullcontext()
    sys.argv = ["genesis", "serve"]
    entry.main()
    """
)


def _run_child(tmp_path: Path, hold: str, **env: str) -> tuple[int, float, str]:
    full_env = dict(os.environ, PYTHONPATH=_SRC, SCRATCH=str(tmp_path), HOLD=hold, **env)
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD],
        env=full_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return proc.returncode, time.monotonic() - t0, proc.stderr


def _phase(tmp_path: Path) -> dict:
    return json.loads((tmp_path / stop_record.FILENAME).read_text())


@pytest.mark.parametrize("hold", ["default", "other"])
def test_a_held_stop_is_cut_off_at_the_bound_and_names_its_thread(tmp_path, hold):
    """``default``: a cancelled to_thread job, which Runner.close joins.
    ``other``: a job on another executor, joined only at interpreter exit,
    after main has recorded the stop, so the watchdog must stay armed."""
    code, elapsed, err = _run_child(tmp_path, hold)
    assert code == 0, err[-2000:]
    # The held thread sleeps 30 s; the margin covers the child's start-up under load.
    assert elapsed < 25, f"took {elapsed:.1f}s: the 0.5 s bound did not end the process"
    assert "Stop held by thread=" in err and "work=_linger" in err, err[-2000:]
    assert "Stop still held 0.5 s after shutdown" in err, err[-2000:]
    # Only the held worker is named: not the main thread, and not asyncio's own
    # thread that joins the executor for Runner.close.
    assert err.count("Stop held by ") == 1, err[-2000:]
    rec = _phase(tmp_path)
    assert rec["phase"] == "cut_off" and rec["bound_s"] == 0.5
    assert any("_linger" in t for t in rec["threads"])
    # One clean-stop record, whichever of main and the watchdog wrote it.
    assert (tmp_path / "clean_stop_writes").read_text() == "x"


def test_a_failing_cutoff_record_still_ends_the_process(tmp_path):
    """The watchdog's recording raising must not keep the process alive."""
    code, elapsed, err = _run_child(tmp_path, "default", RECORD_RAISE="1")
    assert code == 0, err[-2000:]
    assert elapsed < 25
    assert "Recording the stop cutoff failed" in err
    assert _phase(tmp_path)["phase"] == "cut_off"


def test_a_fast_stop_is_recorded_as_stopped_and_not_cut_off(tmp_path):
    code, elapsed, err = _run_child(tmp_path, "none")
    assert code == 0, err[-2000:]
    assert "Stop held by" not in err
    assert _phase(tmp_path)["phase"] == "stopped"
    assert _phase(tmp_path)["clean"] is True
    assert (tmp_path / "clean_stop_writes").read_text() == "x"


def test_a_stop_killed_during_shutdown_leaves_stopping_for_the_next_boot(tmp_path):
    """The #6291 failure: a stop killed before it finished. Nothing runs after
    the kill, so the phase written when shutdown began is what the next boot reads."""
    code, _elapsed, err = _run_child(tmp_path, "kill")
    assert code == -9, err[-2000:]
    assert _phase(tmp_path)["phase"] == "stopping"
    assert not (tmp_path / "clean_stop_writes").exists()


def test_an_expiry_while_main_records_waits_and_does_not_record_twice(tmp_path):
    """Main holds the watchdog's lock while it records (here it writes, then
    pauses past the bound); the expiry waits for it, sees the record written
    and does not write it again."""
    code, _elapsed, err = _run_child(tmp_path, "other", BOUND="0.3", RECORD_DELAY="1.0")
    assert code == 0, err[-2000:]
    assert (tmp_path / "clean_stop_writes").read_text() == "x"
    assert _phase(tmp_path)["phase"] == "cut_off"


async def test_serve_without_lifecycle_arms_nothing_and_records_nothing(tmp_path, monkeypatch):
    """Tests run ``_serve`` in their own process: only ``main`` passes
    ``lifecycle``, so no watchdog can end a test process."""
    import genesis.__main__ as entry
    from genesis.hosting import standalone
    from genesis.runtime.init import secrets

    class _Adapter:
        def __init__(self, **kw):
            import asyncio

            self._shutdown_event = asyncio.Event()
            self._runtime = None

        async def bootstrap(self):
            pass

        async def serve(self):
            pass

        async def shutdown(self):
            pass

    monkeypatch.setattr(standalone, "StandaloneAdapter", _Adapter)
    monkeypatch.setattr(secrets, "unloadable_secrets_file", lambda: None)
    monkeypatch.setattr(stop_record, "is_server", lambda: True)
    monkeypatch.setattr(stop_record, "path", lambda: tmp_path / stop_record.FILENAME)
    exit_watchdog._reset()
    args = type("A", (), {"host": "127.0.0.1", "port": 0, "no_telegram": True})()
    await entry._serve(args)
    assert exit_watchdog._armed is None
    assert not (tmp_path / stop_record.FILENAME).exists()


# ── The boot-side reader ─────────────────────────────────────────────────


class _RT:
    def __init__(self, db=None):
        self._db = db
        self.ok: list[str] = []
        self.failed: list[tuple[str, str, str | None]] = []

    def record_job_success(self, name):
        self.ok.append(name)

    def record_job_failure(self, name, error=None, *, error_type=None, retry=True, **_):
        assert retry is False
        self.failed.append((name, error or "", error_type))


@pytest.fixture
def run_record(tmp_path, monkeypatch):
    monkeypatch.setattr(stop_record, "is_server", lambda: True)
    monkeypatch.setattr(stop_record, "path", lambda: tmp_path / stop_record.FILENAME)

    def _write(body):
        (tmp_path / stop_record.FILENAME).write_text(
            body if isinstance(body, str) else json.dumps(body)
        )

    return _write


@pytest.mark.parametrize(
    ("body", "ok", "failed"),
    [
        ({"phase": "stopped", "at": "t", "clean": True}, ["server_crash", "server_stop"], []),
        ({"phase": "stopped", "at": "t", "clean": False}, ["server_crash"], [("server_stop", "StopUnclean")]),
        ({"phase": "refused", "at": "t", "why": "secrets"}, [], [("server_crash", "RunRefused")]),
        ({"phase": "stopping", "at": "t"}, ["server_crash"], [("server_stop", "StopUnfinished")]),
        ({"phase": "running", "at": "t"}, [], [("server_crash", "RunEndedUnstopped")]),
        ("{not json", [], [("server_stop", "RunRecordUnreadable")]),
        ({"phase": "sideways"}, [], [("server_stop", "RunRecordUnreadable")]),
        (None, [], []),
    ],
)
async def test_the_next_boot_records_how_the_previous_run_ended(
    run_record, tmp_path, body, ok, failed
):
    if body is not None:
        run_record(body)
    rt = _RT()
    await stop_record.record_previous_run(rt)
    assert rt.ok == ok
    assert [(n, t) for n, _e, t in rt.failed] == failed
    assert _phase(tmp_path)["phase"] == "running"


async def test_a_cutoff_records_a_failure_and_an_observation_naming_the_thread(
    run_record,
    tmp_path,
    db,
):
    run_record(
        {"phase": "cut_off", "at": "t", "bound_s": 15.0, "threads": ["thread=x work=_linger at=-"]}
    )
    rt = _RT(db)
    await stop_record.record_previous_run(rt)
    assert rt.ok == ["server_crash"]
    assert rt.failed[0][0] == "server_stop" and "_linger" in rt.failed[0][1]
    cursor = await db.execute(
        "SELECT content, expires_at FROM observations WHERE type = ?",
        (stop_record.OBSERVATION_TYPE,),
    )
    rows = await cursor.fetchall()
    assert len(rows) == 1 and "_linger" in rows[0][0]
    assert rows[0][1] is not None  # 30-day retention, not permanent


async def test_outside_the_server_unit_nothing_is_read_or_written(tmp_path, monkeypatch):
    monkeypatch.setattr(stop_record, "is_server", lambda: False)
    monkeypatch.setattr(stop_record, "path", lambda: tmp_path / stop_record.FILENAME)
    (tmp_path / stop_record.FILENAME).write_text(json.dumps({"phase": "running"}))
    rt = _RT()
    await stop_record.record_previous_run(rt)
    stop_record.mark("stopping")
    assert rt.ok == [] and rt.failed == []
    assert _phase(tmp_path)["phase"] == "running"


async def test_the_reader_runs_after_the_boot_clear_on_a_full_bootstrap_only():
    """The boot clears stale job failures; the reader runs after it so this
    boot's entry survives, and a read-only bootstrap leaves the record alone."""
    import inspect

    from genesis.runtime import _core

    src = inspect.getsource(_core.GenesisRuntime.bootstrap)
    clear = src.index("clear_stale_job_failures(self)")
    read = src.index("stop_record.record_previous_run(self)")
    assert clear < read
    guard = src.rfind("if _full:", clear, read)
    assert guard != -1, "the reader must sit under `if _full:`"


async def test_with_no_run_record_a_valid_clean_stop_counts_as_a_stop(run_record, tmp_path):
    """The first boot with this code: no run file yet, but the previous stop
    left a clean-stop record this boot accepted."""
    rt = _RT()
    rt._db_check_deferred = True
    await stop_record.record_previous_run(rt)
    assert rt.ok == ["server_stop"] and rt.failed == []


async def test_a_failed_cutoff_observation_still_records_the_stop(run_record, tmp_path, monkeypatch, caplog):
    """The observation is best effort: the server_stop failure already names the
    threads, so a database error writing it is logged and the boot goes on."""
    import logging

    run_record({"phase": "cut_off", "at": "t1", "bound_s": 15.0, "threads": ["thread=x"]})

    async def _locked(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(stop_record, "_observe_cutoff", _locked)
    rt = _RT()
    with caplog.at_level(logging.WARNING, logger=stop_record.logger.name):
        await stop_record.record_previous_run(rt)
    assert rt.ok == ["server_crash"]
    assert rt.failed[0][0] == "server_stop" and "thread=x" in rt.failed[0][1]
    assert "Could not write the stop-cutoff observation" in caplog.text
    assert _phase(tmp_path) == {"phase": "running", "at": _phase(tmp_path)["at"]}


def test_an_oversized_record_is_unreadable_without_reading_it_all(run_record, tmp_path):
    run_record('{"phase": "running", "pad": "' + "x" * (stop_record._MAX_BYTES + 10) + '"}')
    rec = stop_record.read()
    assert rec["phase"] == "unreadable" and "over" in rec["why"]


def test_a_stalled_main_thread_does_not_hold_the_bound_open(tmp_path):
    """Main holds the record lock far longer than the watchdog's lock wait (a
    disk stall): the watchdog gives up on the lock and ends the process."""
    code, elapsed, err = _run_child(tmp_path, "other", BOUND="0.3", RECORD_DELAY="30")
    assert code == 0, err[-2000:]
    assert elapsed < 25, f"took {elapsed:.1f}s"
    assert "held its record lock" in err


def test_the_exit_tail_dump_never_ends_the_process(monkeypatch):
    """The dump only names what the tail waits on: ``exit=False``, always."""
    import faulthandler

    import genesis.__main__ as entry

    armed = {}
    monkeypatch.setattr(stop_record, "is_server", lambda: True)
    monkeypatch.setattr(faulthandler, "dump_traceback_later", lambda timeout, **kw: armed.update(kw, timeout=timeout))
    monkeypatch.setattr(entry, "_unit_processes", lambda: [])
    entry._instrument_exit_tail()
    assert armed == {"timeout": entry._EXIT_TAIL_DUMP_S, "exit": False}
