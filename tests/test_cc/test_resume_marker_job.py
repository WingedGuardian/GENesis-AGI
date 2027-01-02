"""The done-marker's morning job: the cron, the child process and job health."""

from __future__ import annotations

import pytest

from genesis.cc.resume_marker import config


class _RT:
    _db = object()

    def __init__(self):
        self.successes, self.failures = [], []

    def record_job_success(self, name):
        self.successes.append(name)

    def record_job_failure(self, name, exc=None):
        self.failures.append((name, str(exc)))


def _job():
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from genesis.runtime.init import resume_marker as init

    sched, rt = AsyncIOScheduler(), _RT()
    init._wire_resume_marker_job(sched, rt)
    return init, sched.get_job(init.JOB_ID), rt


def test_job_is_a_coalescing_morning_cron():
    init, job, _ = _job()
    assert job.max_instances == 1 and job.coalesce
    assert job.misfire_grace_time == 6 * 3600
    fields = {f.name: str(f) for f in job.trigger.fields}
    assert (fields["hour"], fields["minute"]) == ("6", "0")


async def test_off_records_success_without_starting_a_child(monkeypatch):
    init, job, rt = _job()
    monkeypatch.setattr(config, "effective_mode", lambda cfg=None: "off")

    async def boom(argv, timeout_s=0):
        raise AssertionError("off must not start the sweep")

    monkeypatch.setattr(init, "run_child", boom)
    await job.func()
    assert rt.successes == [init.JOB_ID] and rt.failures == []


async def test_child_exit_codes_map_to_job_health(monkeypatch):
    init, job, rt = _job()
    monkeypatch.setattr(config, "effective_mode", lambda cfg=None: "dry")
    results = iter([(0, {"status": "ok"}), (2, {"status": "refused: strip hook not wired"})])

    async def fake(argv, timeout_s=0):
        return next(results)

    monkeypatch.setattr(init, "run_child", fake)
    await job.func()
    await job.func()
    assert rt.successes == [init.JOB_ID]
    assert rt.failures == [(init.JOB_ID, "refused: strip hook not wired")]


def test_sweep_command_runs_the_cli_at_low_priority(monkeypatch):
    from genesis.runtime.init import resume_marker as init

    monkeypatch.setattr(init.shutil, "which", lambda name: f"/usr/bin/{name}")
    argv = init.sweep_command()
    assert argv[:3] == ["nice", "-n", "19"] and argv[3:6] == ["ionice", "-c2", "-n7"]
    assert argv[-3:] == ["-m", "genesis.cc.resume_marker", "run"]
    monkeypatch.setattr(init.shutil, "which", lambda name: None)
    assert init.sweep_command()[1:] == ["-m", "genesis.cc.resume_marker", "run"]


@pytest.mark.real_killpg
async def test_run_child_returns_the_summary_and_kills_a_hung_child():
    import sys

    from genesis.runtime.init import resume_marker as init

    code, summary = await init.run_child(
        [sys.executable, "-c", "import json; print(json.dumps({'status': 'ok'}))"]
    )
    assert (code, summary) == (0, {"status": "ok"})
    with pytest.raises(TimeoutError):
        await init.run_child([sys.executable, "-c", "import time; time.sleep(30)"], 0.5)


def test_learning_init_wires_the_job():
    from pathlib import Path

    src = Path(__file__).resolve().parents[2] / "src/genesis/runtime/init/learning.py"
    assert "_wire_resume_marker_job(rt._learning_scheduler, rt)" in src.read_text()


@pytest.mark.real_killpg
async def test_run_child_kills_the_child_when_the_job_is_cancelled():
    import asyncio
    import os
    import sys

    from genesis.runtime.init import resume_marker as init

    started = asyncio.Event()
    pids = []
    real = asyncio.create_subprocess_exec

    async def spy(*argv, **kw):
        proc = await real(*argv, **kw)
        pids.append(proc.pid)
        started.set()
        return proc

    task = asyncio.create_task(
        init.run_child([sys.executable, "-c", "import time; time.sleep(30)"])
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(init.asyncio, "create_subprocess_exec", spy)
        await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(pids[0], 0)


@pytest.mark.real_killpg
async def test_stop_child_lets_the_sweep_cancel_before_killing_it(tmp_path):
    """SIGTERM reaches the CLI as task cancellation (where the headless runner kills
    each judge's group); SIGKILL comes only after the grace period."""
    import asyncio
    import os
    import sys
    from pathlib import Path

    import aiosqlite

    from genesis.runtime.init import resume_marker as init

    db = tmp_path / "g.db"
    async with aiosqlite.connect(db) as conn:
        await conn.execute("CREATE TABLE t (x)")
    cleaned = tmp_path / "cleaned"
    script = f"""
import asyncio, sys
from genesis.cc.resume_marker import sweep, __main__ as cli
async def forever(db, mode=None):
    print("started", flush=True)
    try:
        await asyncio.sleep(3600)
    except asyncio.CancelledError:
        open({str(cleaned)!r}, "w").close()
        raise
sweep.run_sweep = forever
sys.exit(cli.main(["run", "--dry"]))
"""
    src = Path(init.__file__).resolve().parents[3]
    env = {**os.environ, "GENESIS_DB_PATH": str(db), "PYTHONPATH": str(src)}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, stdout=asyncio.subprocess.PIPE, env=env,
        start_new_session=True,
    )  # fmt: skip
    assert (await asyncio.wait_for(proc.stdout.readline(), 30)).strip() == b"started"
    await init.stop_child(proc, grace_s=20)
    assert cleaned.exists() and proc.returncode != -9  # cancelled, not SIGKILLed


@pytest.mark.real_killpg
async def test_stop_child_kills_a_sweep_that_ignores_sigterm():
    import asyncio
    import sys

    from genesis.runtime.init import resume_marker as init

    script = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('up', flush=True); time.sleep(60)"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, stdout=asyncio.subprocess.PIPE, start_new_session=True
    )
    await asyncio.wait_for(proc.stdout.readline(), 30)
    await init.stop_child(proc, grace_s=0.5)
    assert proc.returncode == -9


_SWEEP_SCRIPT = """
import asyncio, json, sys
from pathlib import Path
from genesis.cc.resume_marker import config, sweep, __main__ as cli
from genesis.db.schema import create_all_tables
import aiosqlite

folder = Path(sys.argv[1])
cfg = dict(config.DEFAULTS, mode="dry", concurrency=2, idle_hours=1)
config.load_config = lambda: dict(cfg)
sweep.project_folder = lambda: folder
sweep.claude_pid_dead = lambda pid, row: True

async def tables():
    async with aiosqlite.connect(sys.argv[2]) as db:
        await create_all_tables(db)
asyncio.run(tables())
print("ready", flush=True)
sys.exit(cli.main(["run", "--dry"]))
"""


@pytest.mark.real_killpg
async def test_sigterm_reaches_the_judges_through_the_real_sweep(tmp_path):
    """The real run_sweep, the real headless runner and a fake claude that hangs:
    after stop_child, no judge process is left, though each ran in its own session."""
    import asyncio
    import json
    import os
    import sys
    from pathlib import Path

    from genesis.runtime.init import resume_marker as init

    folder, bin_dir, home = tmp_path / "projects", tmp_path / "bin", tmp_path / "home"
    for d in (folder, bin_dir, home):
        d.mkdir()
    pids = tmp_path / "judge-pids"
    fake = bin_dir / "claude"
    fake.write_text(f'#!/bin/sh\necho $$ >> "{pids}"\nexec sleep 600\n')
    fake.chmod(0o755)
    old = "2026-01-01T00:00:00Z"
    for n in range(3):
        rows = [
            {"type": "user", "entrypoint": "cli", "timestamp": old, "promptSource": "typed",
             "message": {"role": "user", "content": f"task {n}"}},
            {"type": "assistant", "timestamp": old,
             "message": {"content": [{"type": "text", "text": "Done."}]}},
        ]  # fmt: skip
        path = folder / f"00000000-0000-4000-8000-00000000000{n}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))

    src = Path(init.__file__).resolve().parents[3]
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(home),
        "GENESIS_DB_PATH": str(tmp_path / "g.db"),
        "PYTHONPATH": str(src),
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _SWEEP_SCRIPT, str(folder), str(tmp_path / "g.db"),
        stdout=asyncio.subprocess.PIPE, env=env, start_new_session=True,
    )  # fmt: skip
    assert (await asyncio.wait_for(proc.stdout.readline(), 60)).strip() == b"ready"
    for _ in range(300):  # both concurrent judges have started
        if pids.exists() and len(pids.read_text().split()) >= 2:
            break
        await asyncio.sleep(0.1)
    judges = [int(p) for p in pids.read_text().split()]
    assert len(judges) >= 2
    await init.stop_child(proc, grace_s=45)
    assert proc.returncode != -9  # it exited on SIGTERM, not on the SIGKILL fallback
    alive = []
    for _ in range(50):
        alive = []
        for pid in judges:
            try:
                os.kill(pid, 0)
                alive.append(pid)
            except ProcessLookupError:
                pass
        if not alive:
            break
        await asyncio.sleep(0.1)
    assert alive == []


@pytest.mark.real_killpg
async def test_a_second_cancellation_kills_the_child_and_stays_a_cancellation():
    import asyncio
    import sys

    import pytest

    from genesis.runtime.init import resume_marker as init

    script = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('up', flush=True); time.sleep(60)"
    )
    started = asyncio.Event()
    procs = []
    real = asyncio.create_subprocess_exec

    async def spy(*argv, **kw):
        kw["stdout"] = asyncio.subprocess.PIPE
        proc = await real(*argv, **kw)
        await proc.stdout.readline()
        procs.append(proc)
        started.set()
        return proc

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(init.asyncio, "create_subprocess_exec", spy)
        task = asyncio.create_task(init.run_child([sys.executable, "-c", script]))
        await started.wait()
        task.cancel()  # the first: SIGTERM, then the 60 s grace
        await asyncio.sleep(0.3)
        task.cancel()  # the second, inside the grace
        with pytest.raises(asyncio.CancelledError):
            await task
    assert procs[0].returncode == -9
