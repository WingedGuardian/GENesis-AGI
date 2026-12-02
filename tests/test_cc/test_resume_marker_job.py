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
