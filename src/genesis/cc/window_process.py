"""Prepare and acknowledge the SDK's one owned process launch."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import signal
import sys
from dataclasses import dataclass
from pathlib import Path

from genesis.cc.window_launcher import ENV_KEYS, SCOPE, process_start_ticks
from genesis.util.proc_kill import ProcessCleanupUncertain


@dataclass(frozen=True)
class WindowProcess:
    pid: int
    start_ticks: int


def prepare_window_launcher(
    directory: Path, *, claude: str, env: dict[str, str], scope: list[str],
) -> tuple[Path, dict[str, str]]:
    launcher = directory / "launch"
    script = Path(__file__).with_name("window_launcher.py")
    # -P: the script's own directory is not put on the import path, where this
    # package's types.py would shadow the standard library's.
    command = shlex.join([sys.executable, "-P", str(script), claude, str(directory), str(os.getpid())])
    launcher.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
    launcher.chmod(0o700)
    return launcher, {**env, ENV_KEYS: json.dumps(sorted(env)), SCOPE: json.dumps(scope)}


async def wait_for_window_process(directory: Path, connect: asyncio.Task) -> WindowProcess:
    receipt = directory / "process.json"
    while True:
        try:
            info = json.loads(receipt.read_text())
        except FileNotFoundError:
            if connect.done():
                connect.result()
                raise RuntimeError("Claude SDK connected without a window launch receipt") from None
            await asyncio.sleep(0.02)
            continue
        process = WindowProcess(pid=int(info["pid"]), start_ticks=int(info["start_ticks"]))
        if process.pid <= 1 or process.start_ticks <= 0 or os.getpgid(process.pid) != process.pid:
            raise RuntimeError("window process did not own its process group")
        return process


def acknowledge_window_process(directory: Path) -> None:
    (directory / "approved").touch(exist_ok=False)


def kill_window_group(process: WindowProcess) -> None:
    """Signal the owned group, including descendants that outlive the launcher."""
    if process.pid <= 1 or process.start_ticks <= 0:
        raise ProcessCleanupUncertain("Invalid Claude window process identity", process=process)
    try:
        current = process_start_ticks(process.pid)
    except (FileNotFoundError, ProcessLookupError):
        current = None
    except (OSError, ValueError, IndexError) as exc:
        raise ProcessCleanupUncertain(
            "Cannot verify the Claude window process identity", process=process,
        ) from exc
    if current is not None and current != process.start_ticks:
        raise ProcessCleanupUncertain(
            "Claude window PID now identifies a different process", process=process,
        )
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError as exc:
        raise ProcessCleanupUncertain("Cannot signal the Claude window process group", process=process) from exc
