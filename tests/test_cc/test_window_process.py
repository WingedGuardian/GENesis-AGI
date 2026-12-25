"""The SDK launcher starts only its own group and requires the run receipt."""

import asyncio
import os
from dataclasses import replace

import pytest

from genesis.cc.window_process import (
    acknowledge_window_process,
    kill_window_group,
    prepare_window_launcher,
    wait_for_window_process,
)
from genesis.util.proc_kill import ProcessCleanupUncertain


@pytest.fixture
def stub_claude(tmp_path):
    exe = tmp_path / "claude stub"
    exe.write_text(
        '#!/bin/sh\n'
        'if [ "$1" = -v ]; then printf "stub-version\\n"; exit 0; fi\n'
        'printf "%s:%s:%s\\n" "$RUN_VALUE" "${INHERITED_ONLY-unset}" '
        '"$CLAUDE_CODE_SDK_READS_SESSION_STATE"\n'
        'exec /bin/sleep 30\n'
    )
    exe.chmod(0o700)
    return exe


async def test_version_probe_never_enters_launch_protocol(tmp_path, stub_claude):
    launcher, _ = prepare_window_launcher(
        tmp_path, claude=str(stub_claude), env={}, scope=[],
    )
    proc = await asyncio.create_subprocess_exec(launcher, "-v", stdout=asyncio.subprocess.PIPE)
    stdout, _ = await proc.communicate()
    assert proc.returncode == 0
    assert stdout == b"stub-version\n"
    assert not (tmp_path / "process.json").exists()


@pytest.mark.real_killpg
async def test_real_group_waits_for_ack_and_execs_with_prepared_environment(
    tmp_path, stub_claude,
):
    launcher, env = prepare_window_launcher(
        tmp_path, claude=str(stub_claude), env={"RUN_VALUE": "approved"}, scope=[],
    )
    child = await asyncio.create_subprocess_exec(
        launcher,
        env={**env, "INHERITED_ONLY": "secret-fixture", "CLAUDE_CODE_SDK_READS_SESSION_STATE": "1"},
        stdout=asyncio.subprocess.PIPE,
    )
    connected = asyncio.create_task(child.wait())
    try:
        async with asyncio.timeout(5):
            process = await wait_for_window_process(tmp_path, connected)
            assert process.pid == child.pid == os.getpgid(child.pid)
            assert process.start_ticks > 0
            with pytest.raises(ProcessCleanupUncertain, match="different process"):
                kill_window_group(replace(process, start_ticks=process.start_ticks + 1))
            assert child.returncode is None
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(child.stdout.readline(), timeout=0.05)
            acknowledge_window_process(tmp_path)
            assert await child.stdout.readline() == b"approved:unset:1\n"
    finally:
        if child.returncode is None:
            if (tmp_path / "process.json").exists():
                kill_window_group(await wait_for_window_process(tmp_path, connected))
            else:
                child.kill()
        await connected
    with pytest.raises(ProcessLookupError):
        os.killpg(child.pid, 0)
