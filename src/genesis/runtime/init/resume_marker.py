"""The /resume done-marker's morning sweep on the learning scheduler.

06:00 in the user's timezone, never twice at once. A scheduler that fires late
still runs within six hours; a server that was down at 06:00 skips that morning
(the scheduler keeps its jobs in memory), and the next morning catches up, since
every unjudged session is still a candidate. ``off`` (the default) records
success without starting anything, so a deliberately idle job does not read as
stuck; ``live`` refused for a missing strip hook records a failure, so job
health shows it.

The sweep runs as a child process (``python -m genesis.cc.resume_marker run``),
not on the server's event loop: the classifier reads whole transcripts
synchronously, which would stall the loop for seconds on a large one. The child
runs at the lowest CPU priority and, through ``ionice``, the lowest best-effort
I/O class; the I/O class only takes effect on a disk whose scheduler honours it,
so the per-run cap (``max_judged_per_run``) is what bounds the disk load.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import sys

from genesis.env import user_timezone

logger = logging.getLogger(__name__)

JOB_ID = "resume_marker_sweep"
# A hung-child guard, not a budget: at most max_judged_per_run sessions, two at
# a time, each at most two 240 s judge calls plus one 240 s audit, is about
# 25 / 2 * 720 s = 2.5 h in the worst case.
TIMEOUT_S = 3 * 3600
REFUSED_EXIT = 2
# Time for a SIGTERM'd sweep to cancel: each judge's group kill is immediate and
# its reap is bounded at 30 s (util.proc_kill.DEFAULT_REAP_TIMEOUT_S).
GRACE_S = 60.0


def sweep_command() -> list[str]:
    """The child's argv: the CLI's ``run`` at low CPU and I/O priority where available."""
    argv = [sys.executable, "-m", "genesis.cc.resume_marker", "run"]
    if shutil.which("ionice"):
        argv = ["ionice", "-c2", "-n7", *argv]
    if shutil.which("nice"):
        argv = ["nice", "-n", "19", *argv]
    return argv


async def run_child(argv: list[str], timeout_s: float = TIMEOUT_S) -> tuple[int, dict]:
    """Run the sweep child. Returns ``(exit code, summary)``; a timeout kills its process group."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=None,  # the child's log lines join the server's journal
        start_new_session=True,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout_s)
    except BaseException:  # a timeout, or the job cancelled at shutdown
        await stop_child(proc)
        raise
    try:
        summary = json.loads(stdout or b"{}")
    except ValueError:
        summary = {}
    return proc.returncode, summary if isinstance(summary, dict) else {}


async def stop_child(proc, grace_s: float = GRACE_S) -> None:
    """SIGTERM first, SIGKILL after ``grace_s``.

    The judges' claude processes run in sessions of their own, so no signal to
    the sweep's group reaches them, and their 240 s timeout runs inside the sweep.
    SIGTERM makes the sweep cancel its work (``__main__``), and the headless
    runner's cancellation path kills each judge's process group before the
    sweep exits; SIGKILL is the fallback for a sweep that does not.
    """
    if proc.returncode is not None or not proc.pid or proc.pid <= 1:  # killpg(1) hits every process
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        await asyncio.shield(asyncio.wait_for(proc.wait(), grace_s))
    except BaseException as exc:  # the grace ran out, or a second cancellation
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(BaseException):
            await asyncio.shield(proc.wait())
        if not isinstance(exc, TimeoutError):
            raise  # a cancellation stays a cancellation


def _wire_resume_marker_job(scheduler, rt) -> None:
    from apscheduler.triggers.cron import CronTrigger

    async def _run() -> None:
        if rt._db is None:
            return
        try:
            from genesis.cc.resume_marker import config

            if config.effective_mode() == "off":
                rt.record_job_success(JOB_ID)
                return
            code, summary = await run_child(sweep_command())
            status = summary.get("status", "")
            if code == 0:
                rt.record_job_success(JOB_ID)
            else:
                rt.record_job_failure(JOB_ID, exc=RuntimeError(status or f"sweep exited {code}"))
        except Exception as exc:
            rt.record_job_failure(JOB_ID, exc=exc)
            logger.exception("resume marker sweep failed")

    scheduler.add_job(
        _run,
        CronTrigger(hour=6, minute=0, timezone=user_timezone()),
        id=JOB_ID,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=6 * 3600,
    )
