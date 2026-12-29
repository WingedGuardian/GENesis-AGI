"""Tests for SshIPCAdapter — SSH-based IPC for remote Claude Code dispatch."""

from __future__ import annotations

import json
import shlex
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.modules.external.config import IPCConfig
from genesis.modules.external.ipc import SshIPCAdapter, create_ipc_adapter


class TestSshIPCAdapterInit:
    def test_requires_ssh_host(self):
        config = IPCConfig(method="ssh")
        with pytest.raises(ValueError, match="ssh_host"):
            SshIPCAdapter(config)

    def test_creates_with_valid_config(self):
        config = IPCConfig(
            method="ssh",
            ssh_host="user@host",
            ssh_key="~/.ssh/id_rsa",
            remote_working_dir="/home/user/project",
            remote_claude_path="/usr/local/bin/claude",
        )
        adapter = SshIPCAdapter(config)
        assert adapter.needs_start is False

    @pytest.mark.asyncio
    async def test_start_stop_are_noops(self):
        config = IPCConfig(method="ssh", ssh_host="user@host")
        adapter = SshIPCAdapter(config)
        # Should not raise
        await adapter.start()
        await adapter.stop()


class TestSshIPCAdapterBuildArgs:
    def test_build_ssh_args_with_key(self):
        config = IPCConfig(
            method="ssh",
            ssh_host="user@host",
            ssh_key="/home/test/.ssh/key",
            ssh_connect_timeout=15,
        )
        adapter = SshIPCAdapter(config)
        args = adapter._build_ssh_args("echo hello")
        assert args == [
            "ssh",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=15",
            "-o", "BatchMode=yes",
            "-i", "/home/test/.ssh/key",
            "user@host",
            "echo hello",
        ]

    def test_build_ssh_args_without_key(self):
        config = IPCConfig(method="ssh", ssh_host="user@host")
        adapter = SshIPCAdapter(config)
        args = adapter._build_ssh_args("ls")
        assert "-i" not in args
        assert "user@host" in args
        assert args[-1] == "ls"


class TestBuildRemoteCommandMaxTurns:
    """The per-call --max-turns override (career-outreach's gated flow needs >25)."""

    def _adapter(self):
        return SshIPCAdapter(
            IPCConfig(
                method="ssh",
                ssh_host="user@host",
                remote_working_dir="/home/user/project",
                remote_claude_path="/usr/local/bin/claude",
            )
        )

    def test_default_max_turns_is_25(self):
        cmd = self._adapter()._build_remote_command("sonnet", "high")
        assert "--max-turns 25" in cmd

    @pytest.mark.parametrize("mode", ["prevent", "allow"])
    def test_remote_session_denies_fork_subagents_last(self, monkeypatch, mode):
        """The exact fork rule, shell-quoted, and last: the flag is variadic and
        the prompt arrives on stdin, so nothing follows it to swallow."""
        monkeypatch.setenv("GENESIS_HEADLESS_BACKGROUND", mode)
        cmd = self._adapter()._build_remote_command("sonnet", "high")
        deny = "Agent(fork),ScheduleWakeup,CronCreate,CronDelete,RemoteTrigger,Monitor,PushNotification" if mode == "prevent" else "Agent(fork)"
        assert cmd.endswith(f" --disallowedTools '{deny}'")

    @pytest.mark.parametrize("mode", ["prevent", "allow"])
    def test_remote_session_runs_with_function_hooks_off(self, monkeypatch, mode):
        """The remote claude is a dispatched session like any other
        (genesis.cc.child_env): the flag is an env assignment on its command,
        after the cd so the cd guard is unchanged."""
        monkeypatch.setenv("GENESIS_HEADLESS_BACKGROUND", mode)
        cmd = self._adapter()._build_remote_command("sonnet", "high")
        one_turn = (
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1 CLAUDE_CODE_DISABLE_WORKFLOWS=1 "
            "BASH_MAX_TIMEOUT_MS=7200000 "
            if mode == "prevent"
            else ""
        )
        assert f"&& CLAUDE_CODE_ENABLE_FUNCTION_HOOKS=0 {one_turn}/usr/local/bin/claude -p" in cmd, cmd

    def test_explicit_max_turns_passes_through(self):
        cmd = self._adapter()._build_remote_command("sonnet", "high", 80)
        assert "--max-turns 80" in cmd
        assert "--max-turns 25" not in cmd

    def test_invalid_max_turns_falls_back_to_25(self):
        for bad in (0, -5, None, True, "x"):
            cmd = self._adapter()._build_remote_command("sonnet", "high", bad)
            assert "--max-turns 25" in cmd

    def test_max_turns_clamped_to_adapter_ceiling(self):
        # Codex P2: an absurd override (from any caller, incl. the generic module_call
        # passthrough) is clamped at the adapter, independent of a caller's config cap.
        from genesis.modules.external.ipc import _MAX_TURNS_CEILING

        cmd = self._adapter()._build_remote_command("sonnet", "high", 100000)
        assert f"--max-turns {_MAX_TURNS_CEILING}" in cmd
        assert "--max-turns 100000" not in cmd

    @pytest.mark.asyncio
    async def test_send_cc_forwards_max_turns_from_data(self):
        adapter = self._adapter()
        cc_output = json.dumps(
            {"type": "result", "subtype": "success", "is_error": False, "result": "ok"}
        )
        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (cc_output.encode(), b"")
        mock_proc.returncode = 0
        with patch(
            "genesis.modules.external.ipc.asyncio.create_subprocess_exec",
            return_value=mock_proc,
        ) as mock_exec:
            await adapter.send("dispatch", data={"prompt": "hi", "max_turns": 80}, method="CC")
        remote_cmd = mock_exec.call_args[0][-1]  # last ssh arg = the remote command
        assert "--max-turns 80" in remote_cmd

    @pytest.mark.asyncio
    async def test_send_cc_clamps_timeout_to_ceiling(self):
        # Ceiling-parity with max_turns: an absurd per-call timeout_s (from any caller,
        # incl. the generic module_call passthrough) is clamped at the adapter.
        from genesis.modules.external.ipc import _MAX_TIMEOUT_CEILING

        adapter = self._adapter()
        captured = {}

        async def fake_wait_for(coro, timeout):
            captured["timeout"] = timeout
            coro.close()  # avoid "coroutine never awaited"
            out = json.dumps(
                {"type": "result", "subtype": "success", "is_error": False, "result": "ok"}
            )
            return (out.encode(), b"")

        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        with (
            patch(
                "genesis.modules.external.ipc.asyncio.create_subprocess_exec",
                return_value=mock_proc,
            ),
            patch("genesis.modules.external.ipc.asyncio.wait_for", side_effect=fake_wait_for),
        ):
            await adapter.send(
                "dispatch", data={"prompt": "hi", "timeout_s": 999999}, method="CC"
            )
        assert captured["timeout"] == _MAX_TIMEOUT_CEILING


class TestSshIPCAdapterSend:
    @pytest.mark.asyncio
    async def test_send_cc_dispatch(self):
        config = IPCConfig(
            method="ssh",
            ssh_host="user@host",
            ssh_key="/tmp/key",
            remote_working_dir="/home/user/project",
            remote_claude_path="/usr/local/bin/claude",
            timeout=300,
        )
        adapter = SshIPCAdapter(config)

        cc_output = json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "Hello from remote",
            "session_id": "abc-123",
            "total_cost_usd": 0.05,
            "duration_ms": 2000,
            "usage": {"input_tokens": 10, "output_tokens": 20},
            "modelUsage": {"claude-sonnet-4-6": {}},
        })

        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (cc_output.encode(), b"")
        mock_proc.returncode = 0

        with patch("genesis.modules.external.ipc.asyncio.create_subprocess_exec",
                    return_value=mock_proc) as mock_exec:
            result = await adapter.send("dispatch", data={"prompt": "say hello"}, method="CC")

        assert result["text"] == "Hello from remote"
        assert result["session_id"] == "abc-123"
        assert result["cost_usd"] == 0.05
        assert result["input_tokens"] == 10
        assert result["output_tokens"] == 20
        assert result["model_used"] == "claude-sonnet-4-6"
        assert result["is_error"] is False

        # Verify SSH command was constructed correctly
        call_args = mock_exec.call_args[0]
        assert call_args[0] == "ssh"
        # Verify prompt was piped to stdin
        mock_proc.communicate.assert_awaited_once()
        stdin_data = mock_proc.communicate.call_args[1]["input"]
        assert stdin_data == b"say hello"

    @pytest.mark.asyncio
    async def test_send_cc_requires_prompt(self):
        config = IPCConfig(method="ssh", ssh_host="user@host")
        adapter = SshIPCAdapter(config)
        result = await adapter.send("dispatch", data={}, method="CC")
        assert "error" in result
        assert "prompt" in result["error"]

    @pytest.mark.asyncio
    async def test_send_cc_timeout(self):
        config = IPCConfig(method="ssh", ssh_host="user@host", timeout=1)
        adapter = SshIPCAdapter(config)

        mock_proc = AsyncMock()
        mock_proc.communicate.side_effect = TimeoutError()
        mock_proc.kill = MagicMock()
        mock_proc.wait = AsyncMock()

        with patch("genesis.modules.external.ipc.asyncio.create_subprocess_exec",
                    return_value=mock_proc):
            result = await adapter.send(
                "dispatch",
                data={"prompt": "slow task", "timeout_s": 1},
                method="CC",
            )

        assert "error" in result
        assert "timed out" in result["error"]

    @pytest.mark.asyncio
    async def test_send_cc_nonzero_exit(self):
        config = IPCConfig(method="ssh", ssh_host="user@host")
        adapter = SshIPCAdapter(config)

        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (b"", b"Permission denied")
        mock_proc.returncode = 1

        with patch("genesis.modules.external.ipc.asyncio.create_subprocess_exec",
                    return_value=mock_proc):
            result = await adapter.send("dispatch", data={"prompt": "test"}, method="CC")

        assert "error" in result
        assert "exited 1" in result["error"]
        # The exit code and stderr travel as their own fields, so a caller can report
        # them without parsing the error string (the SHELL path's shape).
        assert result["exit_code"] == 1
        assert result["stderr"] == "Permission denied"

    @pytest.mark.asyncio
    async def test_send_cc_nonzero_exit_passes_result_cause(self):
        # A failed `claude -p --output-format json` puts its cause in stdout's result
        # object; the adapter parses the FULL stdout (the result line is last, past
        # the 2,000-char head cut) and passes the cause on.
        config = IPCConfig(method="ssh", ssh_host="user@host")
        adapter = SshIPCAdapter(config)
        result_line = json.dumps({
            "type": "result", "is_error": True, "api_error_status": 404,
            "terminal_reason": "api_error", "result": "There's an issue with the model.",
        })
        stdout = ("x" * 3000 + "\n" + result_line + "\n").encode()

        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (stdout, b"[claude-code:unrecognized_model]")
        mock_proc.returncode = 1

        with patch("genesis.modules.external.ipc.asyncio.create_subprocess_exec",
                    return_value=mock_proc):
            result = await adapter.send("dispatch", data={"prompt": "test"}, method="CC")

        assert result["exit_code"] == 1
        assert result["result_text"] == "There's an issue with the model."
        assert result["api_error_status"] == 404
        assert result["terminal_reason"] == "api_error"

    @pytest.mark.asyncio
    async def test_send_cc_nonzero_exit_tolerates_null_usage(self):
        # The failure path now parses stdout; a null usage / modelUsage must not raise
        # (a raise would replace the exit code and stderr with a generic error).
        config = IPCConfig(method="ssh", ssh_host="user@host")
        adapter = SshIPCAdapter(config)
        result_line = json.dumps({
            "type": "result", "is_error": True, "usage": None, "modelUsage": None,
            "result": "API Error: Connection refused",
        })
        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (result_line.encode(), b"")
        mock_proc.returncode = 1

        with patch("genesis.modules.external.ipc.asyncio.create_subprocess_exec",
                    return_value=mock_proc):
            result = await adapter.send("dispatch", data={"prompt": "test"}, method="CC")

        assert result["exit_code"] == 1
        assert result["result_text"] == "API Error: Connection refused"

    @pytest.mark.asyncio
    async def test_send_cc_nonzero_exit_non_error_result_is_not_a_cause(self):
        # A non-zero exit whose result line is NOT is_error carries the model's own
        # reply; that text is not a diagnosis and is not passed on as one.
        config = IPCConfig(method="ssh", ssh_host="user@host")
        adapter = SshIPCAdapter(config)
        result_line = json.dumps({"type": "result", "is_error": False, "result": "a draft"})
        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (result_line.encode(), b"hook failed")
        mock_proc.returncode = 1

        with patch("genesis.modules.external.ipc.asyncio.create_subprocess_exec",
                    return_value=mock_proc):
            result = await adapter.send("dispatch", data={"prompt": "test"}, method="CC")

        assert result["exit_code"] == 1
        assert "result_text" not in result

    @pytest.mark.asyncio
    async def test_send_cc_nonzero_exit_keeps_stderr_tail(self):
        # A long stderr keeps its TAIL, where the CLI's final error line sits.
        config = IPCConfig(method="ssh", ssh_host="user@host")
        adapter = SshIPCAdapter(config)

        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (b"", b"w" * 5000 + b"FINAL ERROR")
        mock_proc.returncode = 1

        with patch("genesis.modules.external.ipc.asyncio.create_subprocess_exec",
                    return_value=mock_proc):
            result = await adapter.send("dispatch", data={"prompt": "test"}, method="CC")

        assert result["stderr"].endswith("FINAL ERROR")
        assert len(result["stderr"]) == 2000

    async def _fail_with(self, stdout: bytes, stderr: bytes) -> dict:
        adapter = SshIPCAdapter(IPCConfig(method="ssh", ssh_host="user@host"))
        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (stdout, stderr)
        mock_proc.returncode = 1
        with patch("genesis.modules.external.ipc.asyncio.create_subprocess_exec",
                    return_value=mock_proc):
            return await adapter.send("dispatch", data={"prompt": "test"}, method="CC")

    @pytest.mark.asyncio
    async def test_send_cc_stderr_scrubbed_before_its_tail(self):
        # A credential crossing the 2,000-char cut must be redacted on the WHOLE text
        # first: tailing first strips the `token=` the scrubber keys on and leaves the
        # rest of the value looking like plain text (review finding, Codex's shape).
        stderr = b"OAuth token=" + b"A" * 2240 + b"\nauthentication error"
        result = await self._fail_with(b"", stderr)
        assert "A" * 20 not in result["stderr"]
        assert result["stderr"].endswith("authentication error")

    @pytest.mark.asyncio
    async def test_send_cc_result_text_scrubbed_before_its_tail(self):
        line = json.dumps({
            "type": "result", "is_error": True,
            "result": "token=" + "B" * 2240 + "\nauth failed",
        })
        result = await self._fail_with(line.encode(), b"")
        assert "B" * 20 not in result["result_text"]
        assert result["result_text"].endswith("auth failed")

    @pytest.mark.asyncio
    async def test_send_cc_failure_stdout_is_scrubbed(self):
        # The raw stdout the failure dict returns is scrubbed too: no field of this
        # result carries an unscrubbed slice of the remote's output.
        result = await self._fail_with(b"api_key=" + b"C" * 60 + b"\n", b"")
        assert "C" * 20 not in result["stdout"]

    @pytest.mark.asyncio
    async def test_send_cc_hidden_credential_crossing_the_cut_is_withheld(self):
        # A zero-width char inside `token=` hides the assignment from the redactor; a
        # later cut would then drop the key and leave a bare value. The whole text is
        # also scanned with such chars deleted, and an unredactable hit withholds it.
        stderr = "token=\u200b".encode() + b"F" * 2300 + b"\nerr"
        result = await self._fail_with(b"", stderr)
        assert "F" * 20 not in result["stderr"]
        assert result["stderr"] == "<withheld: unredactable content>"

    @pytest.mark.asyncio
    async def test_send_cc_result_fields_are_typed_or_dropped(self):
        # api_error_status must be an int and terminal_reason a token: free text in
        # either never reaches the returned dict.
        line = json.dumps({
            "type": "result", "is_error": True, "result": "x",
            "api_error_status": "404 token=" + "Q" * 30,
            "terminal_reason": "token=" + "Q" * 30,
        })
        result = await self._fail_with(line.encode(), b"")
        assert result["api_error_status"] is None
        assert result["terminal_reason"] is None

    @pytest.mark.asyncio
    async def test_send_cc_failure_drops_raw_json_stdout(self):
        # JSON escaping hides a credential from the patterns (an escaped quote after
        # `token=`), so once a structured result is parsed its raw stdout is not
        # returned; the decoded, scrubbed result_text carries the cause (review finding).
        line = json.dumps({
            "type": "result", "is_error": True,
            "result": 'auth failed token="' + "L" * 40 + '"',
        })
        result = await self._fail_with(line.encode(), b"")
        assert "L" * 20 not in result["stdout"]
        assert "L" * 20 not in result["result_text"]
        assert result["stdout"] == "<omitted: structured result parsed; see result_text>"

    @pytest.mark.asyncio
    async def test_send_cc_failure_text_withheld_when_scrubber_fails(self):
        # Fail closed: a scrubber error withholds the remote's text, never returns it raw.
        def boom(_text):
            raise RuntimeError("scrubber down")

        with patch("genesis.modules.external.ipc.redact_credentials", boom):
            result = await self._fail_with(b"out api_key=" + b"E" * 40, b"err token=" + b"E" * 40)
        assert result["exit_code"] == 1
        for field in ("stdout", "stderr"):
            assert "E" * 20 not in result[field]
            assert result[field] == "<withheld: output scrubber failed>"

    @pytest.mark.asyncio
    async def test_send_shell_command(self):
        config = IPCConfig(method="ssh", ssh_host="user@host", ssh_key="/tmp/key")
        adapter = SshIPCAdapter(config)

        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (b"2.1.126 (Claude Code)\n", b"")
        mock_proc.returncode = 0

        with patch("genesis.modules.external.ipc.asyncio.create_subprocess_exec",
                    return_value=mock_proc):
            result = await adapter.send("claude --version", method="SHELL")

        assert result["output"] == "2.1.126 (Claude Code)"
        assert result["exit_code"] == 0

    @pytest.mark.asyncio
    async def test_send_unsupported_method(self):
        config = IPCConfig(method="ssh", ssh_host="user@host")
        adapter = SshIPCAdapter(config)
        result = await adapter.send("/api/foo", method="GET")
        assert "error" in result
        assert "does not support" in result["error"]


class TestSshIPCAdapterParseCCOutput:
    def test_parse_valid_result(self):
        output = json.dumps({
            "type": "result",
            "result": "hello",
            "session_id": "s1",
            "total_cost_usd": 0.1,
            "duration_ms": 1000,
            "usage": {"input_tokens": 5, "output_tokens": 10},
            "modelUsage": {"claude-sonnet-4-6": {}},
            "is_error": False,
        })
        result = SshIPCAdapter._parse_cc_output(output)
        assert result["text"] == "hello"
        assert result["cost_usd"] == 0.1
        assert result["model_used"] == "claude-sonnet-4-6"

    def test_parse_multiline_with_noise(self):
        """Non-JSON lines before the result should be ignored."""
        raw = "some debug output\nwarning: something\n" + json.dumps({
            "type": "result", "result": "ok", "session_id": "s2",
            "total_cost_usd": 0.0, "duration_ms": 100,
            "usage": {}, "modelUsage": {}, "is_error": False,
        })
        result = SshIPCAdapter._parse_cc_output(raw)
        assert result["text"] == "ok"

    def test_parse_fallback_no_json(self):
        result = SshIPCAdapter._parse_cc_output("just plain text output")
        assert result["text"] == "just plain text output"
        assert result["parse_fallback"] is True


class TestSshIPCAdapterHealthCheck:
    @pytest.mark.asyncio
    async def test_health_check_success(self):
        config = IPCConfig(
            method="ssh", ssh_host="user@host",
            remote_claude_path="/usr/local/bin/claude",
        )
        adapter = SshIPCAdapter(config)

        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (b"2.1.126\n", b"")
        mock_proc.returncode = 0

        with patch("genesis.modules.external.ipc.asyncio.create_subprocess_exec",
                    return_value=mock_proc):
            assert await adapter.health_check("/version", 200) is True

    @pytest.mark.asyncio
    async def test_health_check_failure(self):
        config = IPCConfig(
            method="ssh", ssh_host="user@host",
            remote_claude_path="/usr/local/bin/claude",
        )
        adapter = SshIPCAdapter(config)

        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (b"", b"command not found")
        mock_proc.returncode = 127

        with patch("genesis.modules.external.ipc.asyncio.create_subprocess_exec",
                    return_value=mock_proc):
            assert await adapter.health_check("/version", 200) is False


class TestIPCFactory:
    def test_create_ssh_adapter(self):
        config = IPCConfig(method="ssh", ssh_host="user@host")
        adapter = create_ipc_adapter(config)
        assert isinstance(adapter, SshIPCAdapter)


class TestSshIPCAdapterCommandInjection:
    """WS-1: caller-supplied model/effort must not inject shell syntax on the remote.

    The remote command is run by the remote shell (it uses `cd ... && claude ...`),
    so every interpolated value must be shell-quoted. These tests assert behaviour:
    after shlex.split (what the remote shell does), a hostile value remains a SINGLE
    token rather than splitting into extra commands/arguments.
    """

    @staticmethod
    def _adapter(working_dir="/home/user/project", claude_path="claude"):
        config = IPCConfig(
            method="ssh",
            ssh_host="user@host",
            remote_working_dir=working_dir,
            remote_claude_path=claude_path,
        )
        return SshIPCAdapter(config)

    @staticmethod
    def _token_after(cmd: str, flag: str) -> str:
        toks = shlex.split(cmd)
        return toks[toks.index(flag) + 1]

    def test_benign_model_effort_unchanged(self):
        cmd = self._adapter()._build_remote_command("sonnet", "high")
        assert self._token_after(cmd, "--model") == "sonnet"
        assert self._token_after(cmd, "--effort") == "high"

    def test_malicious_model_stays_single_token(self):
        payload = "sonnet; touch /tmp/pwned"
        cmd = self._adapter()._build_remote_command(payload, "high")
        assert self._token_after(cmd, "--model") == payload

    def test_malicious_effort_stays_single_token(self):
        payload = "high$(rm -rf /)"
        cmd = self._adapter()._build_remote_command("sonnet", payload)
        assert self._token_after(cmd, "--effort") == payload

    def test_backticks_and_substitution_neutralized(self):
        cmd = self._adapter()._build_remote_command("`id`", "$(whoami)")
        assert self._token_after(cmd, "--model") == "`id`"
        assert self._token_after(cmd, "--effort") == "$(whoami)"

    def test_malicious_working_dir_quoted(self):
        cmd = self._adapter(working_dir="/tmp/x; rm -rf /")._build_remote_command(
            "sonnet", "high"
        )
        toks = shlex.split(cmd)
        assert toks[0] == "cd"
        assert toks[1] == "/tmp/x; rm -rf /"

    @pytest.mark.asyncio
    async def test_send_cc_passes_safely_quoted_command_to_ssh(self):
        """End-to-end: a malicious model reaches ssh as a single quoted argument."""
        adapter = self._adapter()
        payload = "sonnet; rm -rf /"
        cc_output = json.dumps({
            "type": "result", "result": "ok", "session_id": "s",
            "total_cost_usd": 0.0, "duration_ms": 1, "usage": {},
            "modelUsage": {}, "is_error": False,
        })
        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (cc_output.encode(), b"")
        mock_proc.returncode = 0
        with patch("genesis.modules.external.ipc.asyncio.create_subprocess_exec",
                    return_value=mock_proc) as mock_exec:
            await adapter.send(
                "dispatch", data={"prompt": "hi", "model": payload}, method="CC"
            )
        remote_cmd = mock_exec.call_args[0][-1]  # last ssh arg = remote command
        assert self._token_after(remote_cmd, "--model") == payload

    @pytest.mark.asyncio
    async def test_health_check_quotes_remote_claude_path(self):
        """health_check builds a remote command from the config path — quote it too.

        Same injection class as _send_cc: an operator-set remote_claude_path with
        shell metacharacters must not execute on the remote host.
        """
        payload = "claude; rm -rf /"
        config = IPCConfig(method="ssh", ssh_host="user@host", remote_claude_path=payload)
        adapter = SshIPCAdapter(config)
        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (b"2.1.0\n", b"")
        mock_proc.returncode = 0
        with patch("genesis.modules.external.ipc.asyncio.create_subprocess_exec",
                    return_value=mock_proc) as mock_exec:
            await adapter.health_check("/version", 200)
        remote_cmd = mock_exec.call_args[0][-1]
        toks = shlex.split(remote_cmd)
        assert toks[0] == payload  # whole path stays a single token
        assert toks[1] == "--version"
