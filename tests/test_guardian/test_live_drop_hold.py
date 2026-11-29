"""live_drop.hold: update.lock held across a container restart or rollback (#5058).

With ``recovery.live_engine`` on and the checkout on `live`, the action runs
inside one `incus exec` whose resolver holds every update.lock it finds while
a holder child waits on its stdin; the host releases it by closing that stdin.
Driven here against the REAL resolver on a scratch HOME, with `incus exec <c>
-- su - ubuntu -c CMD` replaced by a local `bash -c CMD`: never the real lock,
never incus. The resolver's `systemctl --user` is a stub that fails, and the
user manager's environment is removed, so it can only resolve the scratch HOME."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
import shlex
import subprocess
import time
from unittest.mock import AsyncMock

import pytest

from genesis.guardian import live_drop
from genesis.guardian.config import GuardianConfig


def _config(armed: bool = True) -> GuardianConfig:
    config = GuardianConfig()
    config.recovery.live_engine = armed
    return config


def _env(tmp_path) -> dict:
    """The resolver's environment: HOME at tmp_path/user, a `systemctl` that
    fails, no user manager, and the fd scan limited to tmp_path."""
    (tmp_path / "bin").mkdir(exist_ok=True)
    stub = tmp_path / "bin" / "systemctl"
    stub.write_text("#!/bin/sh\nexit 1\n")
    stub.chmod(0o755)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "GENESIS_HOME")
    }
    env.update(
        HOME=str(tmp_path / "user"),
        GENESIS_LOCK_SCAN_UNDER=str(tmp_path),
        PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}",
    )
    return env


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """A scratch HOME with its update.lock dir, and live_drop's holder client
    pointed at a local shell in it. Yields the lock's path."""
    env = _env(tmp_path)
    home = tmp_path / "user"
    (home / ".genesis" / "locks").mkdir(parents=True)

    async def spawn(*args, **kw):
        assert args[:2] == ("incus", "exec") and args[3:8] == ("--", "su", "-", "ubuntu", "-c")
        return await asyncio.create_subprocess_exec("bash", "-c", args[-1], env=env, **kw)

    monkeypatch.setattr(live_drop, "_spawn", spawn)
    monkeypatch.setattr("genesis.guardian.recovery.container_on_live", AsyncMock(return_value=True))
    return home / ".genesis" / "locks" / "update.lock"


def _free(lock) -> bool:
    fd = os.open(lock, os.O_RDONLY | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


async def test_the_body_runs_holding_update_lock_and_closing_stdin_frees_it(scratch):
    async with live_drop.hold(_config(), approved=False, max_s=60) as held:
        assert held.kind == "" and held.still_held()
        assert not _free(scratch)  # a contender cannot take it while the body runs
        proc = held._client
    # Released by its stdin closing (not killed, not by max_s): the holder
    # exited on its own at once.
    assert proc.returncode == 0
    assert _free(scratch)


async def test_a_lock_held_by_a_deploy_is_a_wait_and_the_body_is_told(scratch):
    deploy = subprocess.Popen(["flock", str(scratch), "sleep", "30"], start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while _free(scratch):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        async with live_drop.hold(_config(), approved=True, max_s=60) as held:
            assert held.kind == live_drop.WAITING_ON_LOCK
            assert "update.lock is held" in held.why
        assert not _free(scratch)  # still the deploy's
    finally:
        if deploy.pid > 1:  # never killpg(1)
            os.killpg(deploy.pid, 9)
        deploy.wait()


@pytest.mark.parametrize("cmd", ["exit 74", "exit 66", "exit 1", "exec sleep 30"])
@pytest.mark.parametrize(
    "approved,status,blocks",
    [(False, "running", True), (True, "running", False), (False, "stopped", False)],
)
async def test_no_handshake_is_unreadable_unless_approved_or_stopped(
    monkeypatch, cmd, approved, status, blocks
):
    async def spawn(*_args, **kw):
        return await asyncio.create_subprocess_exec("sh", "-c", cmd, **kw)

    monkeypatch.setattr(live_drop, "_spawn", spawn)
    monkeypatch.setattr(live_drop, "_HANDSHAKE_S", 0.5)
    monkeypatch.setattr(live_drop, "container_status", AsyncMock(return_value=status))
    monkeypatch.setattr("genesis.guardian.recovery.container_on_live", AsyncMock(return_value=True))
    async with live_drop.hold(_config(), approved=approved, max_s=60) as held:
        assert held.kind == (live_drop.WAITING_ON_UNREADABLE_LOCK if blocks else "")
        # No holder of ours (round 1): never "held", so a step that asks sees
        # the container's own status first; owner-approved, the action is meant
        # to run without the lock, as before.
        assert held.still_held() is approved
        proc = held._client
    assert proc.returncode is not None  # a client that never answered is reaped


@pytest.mark.parametrize("armed,on_live", [(False, True), (True, False)])
async def test_flag_off_or_off_live_starts_nothing(monkeypatch, armed, on_live):
    spawn = AsyncMock()
    monkeypatch.setattr(live_drop, "_spawn", spawn)
    monkeypatch.setattr(
        "genesis.guardian.recovery.container_on_live", AsyncMock(return_value=on_live)
    )
    async with live_drop.hold(_config(armed), approved=False, max_s=60) as held:
        assert held.kind == "" and held.still_held()
    spawn.assert_not_awaited()


async def test_the_hold_ends_at_max_s_and_says_so(scratch):
    async with live_drop.hold(_config(), approved=False, max_s=1) as held:
        assert not _free(scratch)
        deadline = time.monotonic() + 10
        while held.still_held():
            assert time.monotonic() < deadline
            await asyncio.sleep(0.05)
        await asyncio.wait_for(held._client.wait(), 5)
        assert _free(scratch)


async def test_a_cancelled_hold_kills_and_reaps_its_client(scratch):
    entered = asyncio.Event()
    seen = []

    closed_at_kill = []

    async def body():
        async with live_drop.hold(_config(), approved=False, max_s=60) as held:
            client = held._client
            seen.append(client)
            kill = client.kill

            def recording_kill():
                # On the host, killing the client does not stop the holder:
                # only its stdin closing does, so it must close first.
                closed_at_kill.append(client.stdin.is_closing())
                kill()

            client.kill = recording_kill
            entered.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(body())
    await asyncio.wait_for(entered.wait(), 30)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert seen[0].returncode is not None
    assert closed_at_kill == [True]
    deadline = time.monotonic() + 10
    while not _free(scratch):  # the shim's bash is gone with its client
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    with contextlib.suppress(ProcessLookupError):
        os.kill(seen[0].pid, 0)
        pytest.fail("the client outlived the cancelled tick")


async def test_a_home_with_no_lock_dir_gets_one_and_the_hold_takes_its_lock(scratch):
    """Round 1: the handshake means update.lock is ours. A home whose locks/
    dir is absent is not skipped by the hold (a deploy could create it and
    take the lock after the scan): the dir is made, and its lock taken."""
    scratch.parent.rmdir()
    async with live_drop.hold(_config(), approved=False, max_s=60) as held:
        assert held.kind == "" and held.still_held()
        assert scratch.parent.is_dir()
        assert not _free(scratch)  # a contender cannot take it while the body runs
    assert _free(scratch)


async def test_a_hold_that_finds_no_genesis_home_reads_free_as_the_probe_does(scratch, tmp_path):
    """No Genesis home at all: nothing a deploy could lock, and the probe reads
    free. The hold agrees (the handshake comes, the body runs), so an action is
    never stuck between a free probe and an unreadable hold; no home is made."""
    scratch.parent.rmdir()
    scratch.parent.parent.rmdir()
    async with live_drop.hold(_config(), approved=False, max_s=60) as held:
        assert held.kind == "" and held.still_held()
    for cmd in (live_drop.under_lock("echo ran", hold=True), live_drop._LOCK_PROBE + " echo ran"):
        r = subprocess.run(
            ["bash", "-c", cmd], env=_env(tmp_path), capture_output=True, text=True, timeout=20,
        )
        assert r.returncode == 0 and "ran" in r.stdout, (cmd[:40], r.stdout, r.stderr)
    assert not scratch.parent.parent.exists()  # no home is made


def test_only_the_hold_passes_the_hold_mode():
    """The queued restart's command is today's, byte for byte."""
    plain = "exec python3 -I -S -c " + shlex.quote(live_drop._RESOLVER) + " x"
    assert live_drop.under_lock("x") == plain
    assert live_drop.under_lock("x", hold=True) == "GENESIS_LOCK_HOLD=1 " + plain
