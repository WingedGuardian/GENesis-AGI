"""Tests for GuardianRemote SSH wrapper."""

from __future__ import annotations

import json
import signal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.guardian.remote import GuardianRemote


@pytest.fixture
def remote():
    return GuardianRemote(
        host_ip="192.168.1.100",
        host_user="testuser",
        key_path="/tmp/test_key",
        timeout=5.0,
    )


class TestInit:
    def test_requires_host_ip(self):
        with pytest.raises(ValueError, match="host_ip"):
            GuardianRemote(host_ip="", host_user="user")

    def test_requires_host_user(self):
        with pytest.raises(ValueError, match="host_user"):
            GuardianRemote(host_ip="1.2.3.4", host_user="")

    def test_expands_key_path(self):
        r = GuardianRemote(host_ip="1.2.3.4", host_user="u", key_path="~/my_key")
        assert "~" not in r._key_path


class TestSSHCommand:
    @pytest.mark.asyncio
    async def test_success(self, remote):
        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        mock_proc.communicate.return_value = (b'{"ok": true}', b"")
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            ok, output = await remote._ssh_command("status")
        assert ok is True
        assert output == '{"ok": true}'

    @pytest.mark.asyncio
    async def test_failure(self, remote):
        mock_proc = AsyncMock()
        mock_proc.returncode = 1
        mock_proc.communicate.return_value = (b"", b'{"ok": false, "error": "denied"}')
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            ok, output = await remote._ssh_command("bad-command")
        assert ok is False
        assert "denied" in output

    @pytest.mark.asyncio
    async def test_timeout(self, remote):
        mock_proc = AsyncMock()
        mock_proc.pid = 12345
        mock_proc.communicate.side_effect = TimeoutError()
        mock_proc.kill = MagicMock()  # kill() is sync on asyncio.Process
        mock_proc.wait = AsyncMock()
        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            patch("genesis.util.proc_kill.os.killpg") as killpg,  # never a real pgid
        ):
            ok, output = await remote._ssh_command("status")
        assert ok is False
        assert output == "timeout"
        # ssh runs in its own session, so the whole group goes (proxy helpers too)
        killpg.assert_called_once_with(12345, signal.SIGKILL)

    @pytest.mark.asyncio
    async def test_os_error(self, remote):
        with patch(
            "asyncio.create_subprocess_exec",
            side_effect=OSError("No such file"),
        ):
            ok, output = await remote._ssh_command("status")
        assert ok is False
        assert "No such file" in output


class TestStatus:
    @pytest.mark.asyncio
    async def test_parses_json(self, remote):
        with patch.object(
            remote, "_ssh_command",
            return_value=(True, json.dumps({"current_state": "healthy"})),
        ):
            result = await remote.status()
        assert result["current_state"] == "healthy"

    @pytest.mark.asyncio
    async def test_non_json_response(self, remote):
        with patch.object(remote, "_ssh_command", return_value=(True, "not json")):
            result = await remote.status()
        assert result["current_state"] == "unknown"

    @pytest.mark.asyncio
    async def test_unreachable(self, remote):
        with patch.object(remote, "_ssh_command", return_value=(False, "timeout")):
            result = await remote.status()
        assert result["current_state"] == "unreachable"


class TestRestart:
    @pytest.mark.asyncio
    async def test_success(self, remote):
        with patch.object(
            remote, "_ssh_command",
            return_value=(True, '{"ok": true, "action": "restart-timer"}'),
        ):
            assert await remote.restart() is True

    @pytest.mark.asyncio
    async def test_failure(self, remote):
        with patch.object(remote, "_ssh_command", return_value=(False, "timeout")):
            assert await remote.restart() is False


class TestPauseResume:
    @pytest.mark.asyncio
    async def test_pause(self, remote):
        with patch.object(remote, "_ssh_command", return_value=(True, '{"ok": true}')):
            assert await remote.pause() is True

    @pytest.mark.asyncio
    async def test_resume(self, remote):
        with patch.object(remote, "_ssh_command", return_value=(True, '{"ok": true}')):
            assert await remote.resume() is True


class TestSyncGateway:
    @pytest.mark.asyncio
    async def test_parses_json(self, remote):
        with patch.object(
            remote, "_ssh_command",
            return_value=(True,
                          '{"ok": true, "action": "sync-gateway", '
                          '"old_sha": "aaa", "new_sha": "bbb"}'),
        ):
            result = await remote.sync_gateway()
        assert result["ok"] is True
        assert result["new_sha"] == "bbb"

    @pytest.mark.asyncio
    async def test_non_json_success(self, remote):
        with patch.object(remote, "_ssh_command", return_value=(True, "not json")):
            result = await remote.sync_gateway()
        assert result["ok"] is True
        assert "raw" in result

    @pytest.mark.asyncio
    async def test_ssh_failure(self, remote):
        with patch.object(remote, "_ssh_command", return_value=(False, "timeout")):
            result = await remote.sync_gateway()
        assert result["ok"] is False
        assert "error" in result


class TestRehardenKey:
    """Verb call + confirm flow: a changed key must be proven by a SECOND
    fresh SSH connection (which doubles as the dead-man's-switch cancel)."""

    @pytest.mark.asyncio
    async def test_unchanged_needs_no_confirm(self, remote):
        with patch.object(
            remote, "_ssh_command",
            return_value=(True, '{"ok": true, "changed": false}'),
        ) as ssh:
            result = await remote.reharden_key()
        assert result["ok"] is True
        assert result["changed"] is False
        ssh.assert_awaited_once()  # idempotent no-op → no second connection

    @pytest.mark.asyncio
    async def test_changed_confirms_with_second_connection(self, remote):
        with patch.object(
            remote, "_ssh_command",
            side_effect=[
                (True, '{"ok": true, "changed": true, "has_from": true}'),
                (True, '{"ok": true, "changed": false}'),
            ],
        ) as ssh:
            result = await remote.reharden_key()
        assert ssh.await_count == 2
        assert result["ok"] is True
        assert result["changed"] is True
        assert result["confirmed"] is True

    @pytest.mark.asyncio
    async def test_confirm_failure_reports_restore_pending(self, remote):
        """Second connection failing means the rewritten line may not work —
        the host's dead-man's-switch will restore it; surface that instead
        of claiming success."""
        with patch.object(
            remote, "_ssh_command",
            side_effect=[
                (True, '{"ok": true, "changed": true, "has_from": true}'),
                (False, "timeout"),
            ],
        ):
            result = await remote.reharden_key()
        assert result["ok"] is False
        assert result["changed"] is True
        assert result["confirmed"] is False
        assert result["restore_pending"] is True

    @pytest.mark.asyncio
    async def test_ssh_failure(self, remote):
        with patch.object(remote, "_ssh_command", return_value=(False, "timeout")):
            result = await remote.reharden_key()
        assert result["ok"] is False
        assert "error" in result

    @pytest.mark.asyncio
    async def test_non_json_response_is_failure(self, remote):
        """Unlike sync-gateway, an unparseable reharden response is NOT a
        success — we can't know whether the key file changed."""
        with patch.object(remote, "_ssh_command", return_value=(True, "not json")):
            result = await remote.reharden_key()
        assert result["ok"] is False


class TestAddressFamilyPin:
    """_ssh_command must pin AddressFamily=inet for v4/hostname targets so a
    dual-stack resolution can't flip the source address sshd sees (which
    from= matches against). A v6-literal host_ip must NOT get the pin."""

    async def _spawn_args(self, remote_obj) -> list[str]:
        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        mock_proc.communicate.return_value = (b'{"ok": true}', b"")
        with patch(
            "asyncio.create_subprocess_exec", return_value=mock_proc,
        ) as spawn:
            await remote_obj._ssh_command("status")
        return [str(a) for a in spawn.call_args.args]

    @pytest.mark.asyncio
    async def test_v4_literal_gets_pin(self, remote):
        args = await self._spawn_args(remote)
        assert "AddressFamily=inet" in args

    @pytest.mark.asyncio
    async def test_hostname_gets_pin(self):
        r = GuardianRemote(host_ip="guardian.example.internal", host_user="u",
                           key_path="/tmp/test_key")
        args = await self._spawn_args(r)
        assert "AddressFamily=inet" in args

    @pytest.mark.asyncio
    async def test_v6_literal_skips_pin(self):
        r = GuardianRemote(host_ip="fd00::1", host_user="u",
                           key_path="/tmp/test_key")
        args = await self._spawn_args(r)
        assert "AddressFamily=inet" not in args


class TestProvisioningExecutors:
    """EXECUTE-only executors: client-side validation + exact command + per-call
    timeout override + JSON parsing. Approval is NOT done here."""

    @pytest.mark.asyncio
    async def test_provision_status_reads(self, remote):
        with patch.object(remote, "_ssh_command",
                          AsyncMock(return_value=(True, '{"ok": true, "capacity": {}}'))) as m:
            res = await remote.provision_status()
        assert res["ok"] is True
        cmd, kw = m.call_args.args[0], m.call_args.kwargs
        assert cmd == "provision-status"
        assert kw["timeout"] == 70.0

    @pytest.mark.asyncio
    async def test_grow_disk_valid_sends_exact_command(self, remote):
        with patch.object(remote, "_ssh_command",
                          AsyncMock(return_value=(True, '{"ok": true, "stage": "executed"}'))) as m:
            res = await remote.request_grow_disk("scsi1", 32)
        assert res["ok"] is True
        assert m.call_args.args[0] == "provision-grow-disk scsi1 32"
        assert m.call_args.kwargs["timeout"] == 660.0

    @pytest.mark.asyncio
    async def test_grow_disk_bad_disk_never_dials(self, remote):
        with patch.object(remote, "_ssh_command", AsyncMock()) as m:
            res = await remote.request_grow_disk("sda1", 32)
        assert res["ok"] is False and "invalid disk" in res["error"]
        m.assert_not_called()

    @pytest.mark.asyncio
    async def test_grow_disk_bad_gib_never_dials(self, remote):
        with patch.object(remote, "_ssh_command", AsyncMock()) as m:
            assert (await remote.request_grow_disk("scsi1", 0))["ok"] is False
            assert (await remote.request_grow_disk("scsi1", 1000))["ok"] is False
        m.assert_not_called()

    @pytest.mark.asyncio
    async def test_grow_memory_validates_range(self, remote):
        with patch.object(remote, "_ssh_command",
                          AsyncMock(return_value=(True, '{"ok": true}'))) as m:
            assert (await remote.request_grow_memory(99))["ok"] is False   # too small
            m.assert_not_called()
            await remote.request_grow_memory(24576)
            assert m.call_args.args[0] == "provision-grow-memory 24576"
            assert m.call_args.kwargs["timeout"] == 180.0

    @pytest.mark.asyncio
    async def test_storage_expand_command(self, remote):
        with patch.object(remote, "_ssh_command",
                          AsyncMock(return_value=(True, '{"ok": true}'))) as m:
            await remote.storage_expand()
        assert m.call_args.args[0] == "storage-expand"
        assert m.call_args.kwargs["timeout"] == 660.0

    @pytest.mark.asyncio
    async def test_non_json_response_is_error(self, remote):
        with patch.object(remote, "_ssh_command",
                          AsyncMock(return_value=(True, "not json"))):
            res = await remote.provision_status()
        assert res["ok"] is False and res["error"] == "non-JSON response"

    @pytest.mark.asyncio
    async def test_ssh_failure_surfaces_as_error(self, remote):
        with patch.object(remote, "_ssh_command",
                          AsyncMock(return_value=(False, "timeout"))):
            res = await remote.request_grow_disk("scsi1", 32)
        assert res["ok"] is False and "timeout" in res["error"]


class TestVersionTimeout:
    """version() must pass a longer wait than the instance default — it now
    also runs `claude auth status` host-side, which can exceed 10s and would
    make version() return `unreachable`, skipping EVERY reconciler."""

    @pytest.mark.asyncio
    async def test_version_uses_extended_timeout(self, remote):
        from genesis.guardian.remote import _VERSION_TIMEOUT
        mock_ssh = AsyncMock(return_value=(True, "{}"))
        with patch.object(remote, "_ssh_command", new=mock_ssh):
            await remote.version()
        mock_ssh.assert_awaited_once_with("version", timeout=_VERSION_TIMEOUT)
        assert remote._timeout < _VERSION_TIMEOUT

    @pytest.mark.asyncio
    async def test_version_passes_through_new_fields(self, remote):
        payload = {"cc_version": "1.2.3", "cc_logged_in": True,
                   "cc_token_present": False, "cc_token_age_days": -1}
        with patch.object(remote, "_ssh_command",
                          new=AsyncMock(return_value=(True, json.dumps(payload)))):
            got = await remote.version()
        assert got["cc_logged_in"] is True
        assert got["cc_token_age_days"] == -1


class TestContainerCapacityExecutors:
    """EXECUTE-only container-capacity executors (PR-C): client-side range
    validation, exact command + `-` sentinel token construction, per-call
    timeout override. Approval is NOT done here (the caller obtains it)."""

    @pytest.mark.asyncio
    async def test_grow_root_valid_sends_exact_command(self, remote):
        from genesis.guardian.remote import _GROW_ROOT_TIMEOUT
        with patch.object(remote, "_ssh_command",
                          AsyncMock(return_value=(True, '{"ok": true, "verified": true}'))) as m:
            res = await remote.request_grow_root(40)
        assert res["ok"] is True
        assert m.call_args.args[0] == "grow-root 40"
        assert m.call_args.kwargs["timeout"] == _GROW_ROOT_TIMEOUT

    @pytest.mark.asyncio
    async def test_grow_root_out_of_range_never_dials(self, remote):
        with patch.object(remote, "_ssh_command", AsyncMock()) as m:
            assert (await remote.request_grow_root(0))["ok"] is False
            assert (await remote.request_grow_root(10000))["ok"] is False
        m.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_limits_both_axes_sends_exact_command(self, remote):
        from genesis.guardian.remote import _SET_LIMITS_TIMEOUT
        with patch.object(remote, "_ssh_command",
                          AsyncMock(return_value=(True, '{"ok": true}'))) as m:
            res = await remote.request_set_container_limits(20480, 4)
        assert res["ok"] is True
        assert m.call_args.args[0] == "set-container-limits 20480 4"
        assert m.call_args.kwargs["timeout"] == _SET_LIMITS_TIMEOUT

    @pytest.mark.asyncio
    async def test_set_limits_mem_only_uses_dash_sentinel(self, remote):
        with patch.object(remote, "_ssh_command",
                          AsyncMock(return_value=(True, '{"ok": true}'))) as m:
            await remote.request_set_container_limits(20480, None)
        assert m.call_args.args[0] == "set-container-limits 20480 -"

    @pytest.mark.asyncio
    async def test_set_limits_cpu_only_uses_dash_sentinel(self, remote):
        with patch.object(remote, "_ssh_command",
                          AsyncMock(return_value=(True, '{"ok": true}'))) as m:
            await remote.request_set_container_limits(None, 4)
        assert m.call_args.args[0] == "set-container-limits - 4"

    @pytest.mark.asyncio
    async def test_set_limits_both_none_never_dials(self, remote):
        with patch.object(remote, "_ssh_command", AsyncMock()) as m:
            res = await remote.request_set_container_limits(None, None)
        assert res["ok"] is False and "nothing to do" in res["error"]
        m.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_limits_bad_mem_never_dials(self, remote):
        with patch.object(remote, "_ssh_command", AsyncMock()) as m:
            assert (await remote.request_set_container_limits(99, None))["ok"] is False
            assert (await remote.request_set_container_limits(10_000_000, None))["ok"] is False
        m.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_limits_bad_cpu_never_dials(self, remote):
        with patch.object(remote, "_ssh_command", AsyncMock()) as m:
            assert (await remote.request_set_container_limits(None, 0))["ok"] is False
            assert (await remote.request_set_container_limits(None, 1000))["ok"] is False
        m.assert_not_called()


class TestVzdumpStatus:
    """The verify probe must not lose a terminal state across the SSH boundary."""

    @pytest.mark.asyncio
    async def test_failed_state_survives_nonzero_exit(self, remote):
        """Regression (Codex P2): a terminally-FAILED backup makes the host verb
        emit ok:false → SSH exits nonzero. The JSON body still carries
        state="failed"; the client must parse it, not discard it as transient
        (which would make the poller wait the full wall bound instead of
        stopping)."""
        body = ('{"ok": false, "stage": "task_failed", "state": "failed", '
                '"upid": "UPID:pve:1:1:1:vzdump:100:u@p!t:", "error": "job errors"}')
        with patch.object(remote, "_ssh_command",
                          return_value=(False, body)):  # nonzero exit
            res = await remote.request_vzdump_status(
                "UPID:pve:1:1:1:vzdump:100:u@p!t:",
            )
        assert res["state"] == "failed", "terminal state must survive nonzero exit"
        assert res["error"] == "job errors"

    @pytest.mark.asyncio
    async def test_verified_and_running_states_parse(self, remote):
        for state, exit_ok in [("verified", True), ("running", True)]:
            with patch.object(remote, "_ssh_command",
                              return_value=(exit_ok, f'{{"ok": true, "state": "{state}"}}')):
                res = await remote.request_vzdump_status()
            assert res["state"] == state

    @pytest.mark.asyncio
    async def test_real_transport_failure_is_transient_no_state(self, remote):
        """A genuine SSH/timeout failure yields non-JSON → transient form with
        no state, so the poller keeps retrying (never a false 'failed')."""
        with patch.object(remote, "_ssh_command", return_value=(False, "timeout")):
            res = await remote.request_vzdump_status()
        assert res["ok"] is False
        assert "state" not in res

    @pytest.mark.asyncio
    async def test_invalid_upid_rejected_before_ssh(self, remote):
        called = False

        async def _spy(*a, **k):
            nonlocal called
            called = True
            return (True, "{}")

        with patch.object(remote, "_ssh_command", new=_spy):
            res = await remote.request_vzdump_status("not-a-upid")
        assert not res["ok"] and "invalid UPID" in res["error"]
        assert not called, "malformed UPID must never reach the gateway"


class TestCancellationKillsTheSshChild:
    """A caller's own deadline (an outer asyncio.wait_for) cancels _ssh_command.

    MEASURED before the fix: with a fake ssh that hangs, a cancelled call returned
    while the ssh child lived on, reparented to PID 1, and the interpreter then
    printed an "Event loop is closed" traceback at teardown.
    """

    def test_outer_timeout_leaves_no_ssh_process(self, tmp_path, monkeypatch):
        import asyncio
        import os
        import time

        pidfile = tmp_path / "ssh.pid"
        fake = tmp_path / "ssh"
        fake.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 30\n")
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
        r = GuardianRemote(host_ip="192.0.2.10", host_user="tester", key_path="/nonexistent")

        async def call():
            return await asyncio.wait_for(r._ssh_command("ram-status", timeout=60), 2.0)

        with pytest.raises(TimeoutError):
            asyncio.run(call())
        assert pidfile.exists(), "the fake ssh never started: the test proves nothing"
        pid = int(pidfile.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(pid, 9)
        pytest.fail("the ssh child outlived the cancelled call")

    def test_outer_timeout_also_ends_a_proxy_helper(self, tmp_path, monkeypatch):
        # A ProxyCommand helper is a child of ssh holding its pipes; killing only
        # the ssh pid left it running (review, round 2). The group kill ends it.
        import asyncio
        import os
        import time

        helper_pid = tmp_path / "helper.pid"
        fake = tmp_path / "ssh"
        fake.write_text(
            f"#!/bin/sh\nsleep 30 &\necho $! > {helper_pid}\nexec sleep 30\n"
        )
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
        r = GuardianRemote(host_ip="192.0.2.10", host_user="tester", key_path="/nonexistent")

        async def call():
            return await asyncio.wait_for(r._ssh_command("ram-status", timeout=60), 2.0)

        with pytest.raises(TimeoutError):
            asyncio.run(call())
        assert helper_pid.exists(), "the helper never started: the test proves nothing"
        pid = int(helper_pid.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(pid, 9)
        pytest.fail("the proxy helper outlived the cancelled call")

    def test_a_helper_outliving_an_exited_ssh_is_still_ended(self, tmp_path, monkeypatch):
        # The leader exits first and leaves its helper holding the pipes: the
        # cancel path must still kill the group (round-2 audit, MEASURED orphan).
        import asyncio
        import os
        import time

        helper_pid = tmp_path / "helper.pid"
        fake = tmp_path / "ssh"
        fake.write_text(f"#!/bin/sh\nsleep 30 &\necho $! > {helper_pid}\nexit 0\n")
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
        r = GuardianRemote(host_ip="192.0.2.10", host_user="tester", key_path="/nonexistent")

        async def call():
            return await asyncio.wait_for(r._ssh_command("ram-status", timeout=60), 1.5)

        with pytest.raises(TimeoutError):
            asyncio.run(call())
        assert helper_pid.exists(), "the helper never started: the test proves nothing"
        pid = int(helper_pid.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(pid, 9)
        pytest.fail("the helper outlived a cancelled call whose ssh had already exited")


class TestDiskLimits:
    """request_disk_limits (#5161): result fields survive a non-zero exit."""

    @pytest.mark.asyncio
    async def test_valid_sends_exact_command(self, remote):
        out = json.dumps({"ok": True, "action": "set_disk_limits", "outcome": "applied"})
        with patch.object(remote, "_ssh_command", AsyncMock(return_value=(True, out))) as m:
            res = await remote.request_disk_limits("scsi1", "iops_rd=500,mbps_wr=40")
        assert res["outcome"] == "applied"
        assert m.call_args.args[0] == "provision-disk-limits scsi1 iops_rd=500,mbps_wr=40"
        assert m.call_args.kwargs["timeout"] == 660.0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", ["failed", "unverified", "refused"])
    async def test_a_non_zero_exit_keeps_the_fields(self, remote, outcome):
        out = json.dumps({"ok": False, "action": "set_disk_limits", "outcome": outcome,
                          "before": {"iops": "5"}, "error": "x" * 400})
        with patch.object(remote, "_ssh_command", AsyncMock(return_value=(False, out))):
            res = await remote.request_disk_limits("scsi1", "iops_rd=500")
        assert res["outcome"] == outcome and res["before"] == {"iops": "5"}
        assert len(res["error"]) == 400

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reply", [(False, "timeout"), (False, ""), (True, "not json")])
    async def test_no_json_reply_reads_unverified(self, remote, reply):
        with patch.object(remote, "_ssh_command", AsyncMock(return_value=reply)):
            res = await remote.request_disk_limits("scsi1", "iops_rd=500")
        assert res["ok"] is False and res["outcome"] == "unverified"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("disk", "limits"),
        [("sda1", "iops=5"), ("scsi1", "bps_rd=5"), ("scsi1", "iops=5; id"), ("scsi1", "")],
    )
    async def test_invalid_input_never_dials(self, remote, disk, limits):
        with patch.object(remote, "_ssh_command", AsyncMock()) as m:
            res = await remote.request_disk_limits(disk, limits)
        assert res["outcome"] == "refused"
        m.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_gateway_that_predates_the_verb_reads_refused(self, remote):
        with patch.object(remote, "_ssh_command",
                          AsyncMock(return_value=(False, '{"ok": false, "error": "denied"}'))):
            res = await remote.request_disk_limits("scsi1", "iops_rd=500")
        assert res["outcome"] == "refused" and "does not know this verb" in res["error"]



class TestResetStateRefusal:
    @pytest.mark.asyncio
    async def test_a_json_refusal_comes_back_as_its_own_fields(self, remote):
        """The gateway refuses with JSON on stderr ("busy" while a Guardian check
        runs); the caller needs that field, not an opaque error string."""
        refusal = '{"ok": false, "busy": true, "error": "a Guardian check is running"}'
        with patch.object(remote, "_ssh_command", return_value=(False, refusal)):
            result = await remote.reset_state()
        assert result["ok"] is False and result["busy"] is True

    @pytest.mark.asyncio
    async def test_a_plain_failure_is_still_an_error_string(self, remote):
        with patch.object(remote, "_ssh_command", return_value=(False, "ssh: timeout")):
            result = await remote.reset_state()
        assert result == {"ok": False, "error": "ssh: timeout"}
