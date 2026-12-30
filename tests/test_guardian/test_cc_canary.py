"""Daily auth canary for the Guardian's recovery brain (guardian/cc_canary.py).

A stub `claude` on disk stands in for the real one, so nothing here makes a
real call. The canary must page once per failure episode with Claude Code's
own reason, page an all-clear on recovery, and run at most once per interval.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from genesis.guardian.cc_canary import maybe_run_cc_canary
from genesis.guardian.config import GuardianConfig
from genesis.guardian.diagnosis import DiagnosisEngine

_FAIL = json.dumps(
    {
        "type": "result",
        "is_error": True,
        "terminal_reason": "api_error",
        "result": "Failed to authenticate. API Error: 401 Invalid bearer token",
        "api_error_status": 401,
    }
)
_OK = json.dumps({"type": "result", "is_error": False, "result": "ok"})


def _stub(tmp_path, body: str, code: int):
    calls = tmp_path / "calls"
    stub = tmp_path / "claude"
    stub.write_text(
        f'#!/bin/sh\necho "$*" >> "{calls}"\ncat <<\'STUBEOF\'\n{body}\nSTUBEOF\nexit {code}\n'
    )
    stub.chmod(0o755)
    return stub, calls


def _setup(tmp_path, monkeypatch, body: str, code: int, **cc):
    stub, calls = _stub(tmp_path, body, code)
    config = GuardianConfig()
    config.state_dir = str(tmp_path / "state")
    config.cc.path = str(stub)
    config.cc.work_dir = str(tmp_path / "work")
    for k, v in cc.items():
        setattr(config.cc, k, v)
    config.state_path.mkdir(parents=True, exist_ok=True)
    # The canary also watches guardian.yaml's ctime; point it at a missing file
    # so the repo's own copy never counts as a change. (These tests use a fixed
    # 2026-11-18 clock, so a real file's ctime would be "in the future" and
    # ignored anyway; this keeps them from depending on that filter.)
    monkeypatch.setenv("GUARDIAN_CONFIG", str(tmp_path / "no-such-guardian.yaml"))
    monkeypatch.setattr(
        "genesis.guardian.diagnosis.DiagnosisEngine._resolve_cc_env",
        AsyncMock(return_value=None),
    )
    dispatcher = AsyncMock()
    dispatcher.send_or_queue = AsyncMock(return_value=True)
    return config, DiagnosisEngine(config), dispatcher, calls


def _state(config) -> dict:
    return json.loads((config.state_path / "cc_canary.json").read_text())


@pytest.mark.asyncio
async def test_success_records_ok_and_pages_nothing(tmp_path, monkeypatch):
    config, engine, dispatcher, calls = _setup(tmp_path, monkeypatch, _OK, 0)
    await maybe_run_cc_canary(config, engine, dispatcher)
    assert _state(config)["ok"] is True
    dispatcher.send_or_queue.assert_not_awaited()
    assert "-p" in calls.read_text()


@pytest.mark.asyncio
async def test_failure_pages_once_with_claude_codes_own_reason(tmp_path, monkeypatch):
    config, engine, dispatcher, _ = _setup(tmp_path, monkeypatch, _FAIL, 1)
    now = datetime(2026, 11, 18, 12, tzinfo=UTC)
    await maybe_run_cc_canary(config, engine, dispatcher, now=now)
    (alert,) = [c.args[0] for c in dispatcher.send_or_queue.await_args_list]
    assert alert.severity == "warning"
    assert "cannot authenticate" in alert.title
    assert "Failed to authenticate" in alert.body and "api_error_status 401" in alert.body
    assert _state(config)["alerted"] is True
    # The next due run that still fails does not page again.
    await maybe_run_cc_canary(config, engine, dispatcher, now=now + timedelta(hours=25))
    assert dispatcher.send_or_queue.await_count == 1


@pytest.mark.asyncio
async def test_recovery_after_a_failure_pages_an_all_clear(tmp_path, monkeypatch):
    config, engine, dispatcher, _ = _setup(tmp_path, monkeypatch, _FAIL, 1)
    now = datetime(2026, 11, 18, 12, tzinfo=UTC)
    await maybe_run_cc_canary(config, engine, dispatcher, now=now)
    _stub(tmp_path, _OK, 0)  # the brain can authenticate again
    await maybe_run_cc_canary(config, engine, dispatcher, now=now + timedelta(hours=25))
    severities = [c.args[0].severity for c in dispatcher.send_or_queue.await_args_list]
    assert severities == ["warning", "info"]
    assert _state(config)["alerted"] is False


@pytest.mark.parametrize(
    ("body", "code", "status", "reason"),
    [
        (_OK, 0, "ok", "ok"),
        (_FAIL, 0, "failed", "exit 0: Failed to authenticate"),
        (_FAIL, 1, "failed", "exit 1: Failed to authenticate"),
        ("", 0, "unconfirmed", "exit 0 with empty output"),
        ("{not json SECRET-OUTPUT", 0, "unconfirmed", "exit 0 with invalid JSON"),
        (
            '{"type": "system", "is_error": false, "note": "SECRET-OUTPUT"}',
            0,
            "unconfirmed",
            "exit 0 with unrecognized result",
        ),
        ('{"type": "result", "result": "ok"}', 0, "unconfirmed", "exit 0 with unrecognized result"),
        (
            '{"type": "result", "is_error": 0, "result": "ok"}',
            0,
            "unconfirmed",
            "exit 0 with unrecognized result",
        ),
        ('["ok"]', 0, "unconfirmed", "exit 0 with unrecognized result"),
    ],
    ids=[
        "success",
        "reported-error",
        "command-failure",
        "empty",
        "invalid",
        "other-dict",
        "no-is-error",
        "zero-is-error",
        "list",
    ],
)
@pytest.mark.asyncio
async def test_only_a_recognized_success_records_ok(
    tmp_path, monkeypatch, body, code, status, reason
):
    config, engine, dispatcher, _ = _setup(tmp_path, monkeypatch, body, code)
    await maybe_run_cc_canary(config, engine, dispatcher)
    state = _state(config)
    assert state["status"] == status
    assert state["ok"] is (status == "ok")
    assert state["reason"].startswith(reason)
    alerts = [c.args[0] for c in dispatcher.send_or_queue.await_args_list]
    assert [a.severity for a in alerts] == ([] if status == "ok" else ["warning"])
    # The raw output never reaches the page or the saved state.
    assert all("SECRET-OUTPUT" not in a.body for a in alerts)
    assert "SECRET-OUTPUT" not in state["reason"]


@pytest.mark.parametrize("body", ["", "not json", '{"type": "system"}'])
@pytest.mark.asyncio
async def test_an_unconfirmed_result_does_not_clear_a_failure(tmp_path, monkeypatch, body):
    config, engine, dispatcher, _ = _setup(tmp_path, monkeypatch, _FAIL, 1)
    now = datetime(2026, 11, 18, 12, tzinfo=UTC)
    await maybe_run_cc_canary(config, engine, dispatcher, now=now)
    _stub(tmp_path, body, 0)  # exits 0 but proves nothing
    await maybe_run_cc_canary(config, engine, dispatcher, now=now + timedelta(hours=25))
    severities = [c.args[0].severity for c in dispatcher.send_or_queue.await_args_list]
    assert severities == ["warning"]  # no all-clear, and no second page
    state = _state(config)
    assert state["alerted"] is True and state["ok"] is False
    assert state["status"] == "unconfirmed"
    # A confirmed success afterwards still clears it.
    _stub(tmp_path, _OK, 0)
    await maybe_run_cc_canary(config, engine, dispatcher, now=now + timedelta(hours=50))
    severities = [c.args[0].severity for c in dispatcher.send_or_queue.await_args_list]
    assert severities == ["warning", "info"]
    assert _state(config)["alerted"] is False


@pytest.mark.asyncio
async def test_runs_at_most_once_per_interval(tmp_path, monkeypatch):
    config, engine, dispatcher, calls = _setup(tmp_path, monkeypatch, _OK, 0)
    now = datetime(2026, 11, 18, 12, tzinfo=UTC)
    await maybe_run_cc_canary(config, engine, dispatcher, now=now)
    await maybe_run_cc_canary(config, engine, dispatcher, now=now + timedelta(hours=23))
    assert len(calls.read_text().splitlines()) == 1
    await maybe_run_cc_canary(config, engine, dispatcher, now=now + timedelta(hours=24))
    assert len(calls.read_text().splitlines()) == 2


@pytest.mark.asyncio
async def test_disabled_canary_never_runs(tmp_path, monkeypatch):
    config, engine, dispatcher, calls = _setup(tmp_path, monkeypatch, _OK, 0, canary_enabled=False)
    await maybe_run_cc_canary(config, engine, dispatcher)
    assert not calls.exists()
    assert not (config.state_path / "cc_canary.json").exists()


@pytest.mark.asyncio
async def test_a_page_that_could_not_be_sent_is_tried_again_next_run(tmp_path, monkeypatch):
    config, engine, dispatcher, _ = _setup(tmp_path, monkeypatch, _FAIL, 1)
    dispatcher.send_or_queue = AsyncMock(return_value=False)
    now = datetime(2026, 11, 18, 12, tzinfo=UTC)
    await maybe_run_cc_canary(config, engine, dispatcher, now=now)
    assert _state(config)["alerted"] is False
    dispatcher.send_or_queue = AsyncMock(return_value=True)
    await maybe_run_cc_canary(config, engine, dispatcher, now=now + timedelta(hours=25))
    assert dispatcher.send_or_queue.await_count == 1


@pytest.mark.asyncio
async def test_the_canary_uses_the_diagnosis_credentials(tmp_path, monkeypatch):
    config, engine, dispatcher, _ = _setup(tmp_path, monkeypatch, _OK, 0)
    resolver = AsyncMock(
        return_value={"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-SYNTHETIC", "PATH": "/usr/bin:/bin"}
    )
    monkeypatch.setattr("genesis.guardian.diagnosis.DiagnosisEngine._resolve_cc_env", resolver)
    await maybe_run_cc_canary(config, engine, dispatcher)
    resolver.assert_awaited_once()
    assert _state(config)["ok"] is True


@pytest.mark.asyncio
async def test_the_canary_runs_the_configured_model(tmp_path, monkeypatch):
    config, engine, dispatcher, calls = _setup(tmp_path, monkeypatch, _OK, 0, model="opus")
    await maybe_run_cc_canary(config, engine, dispatcher)
    assert "--model opus" in calls.read_text()


@pytest.mark.asyncio
async def test_an_unwritable_state_file_skips_the_run(tmp_path, monkeypatch):
    config, engine, dispatcher, calls = _setup(tmp_path, monkeypatch, _FAIL, 1)

    def _refuse(*_a, **_k):
        raise OSError("read-only")

    monkeypatch.setattr("genesis.guardian.cc_canary.atomic_write_text", _refuse)
    await maybe_run_cc_canary(config, engine, dispatcher)
    assert not calls.exists()  # never ran, so it cannot run (and page) every tick
    dispatcher.send_or_queue.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_clock_that_went_backwards_does_not_silence_the_canary(tmp_path, monkeypatch):
    config, engine, dispatcher, calls = _setup(tmp_path, monkeypatch, _OK, 0)
    now = datetime(2026, 11, 18, 12, tzinfo=UTC)
    (config.state_path / "cc_canary.json").write_text(
        json.dumps({"last_run_at": (now + timedelta(days=30)).isoformat(), "ok": True})
    )
    await maybe_run_cc_canary(config, engine, dispatcher, now=now)
    assert calls.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["prevent", "allow"])
async def test_a_fresh_work_dir_still_runs_without_mcp_servers(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("GENESIS_HEADLESS_BACKGROUND", mode)
    # No diagnosis has ever run, so nothing else has written the empty config.
    config, engine, dispatcher, calls = _setup(tmp_path, monkeypatch, _OK, 0)
    await maybe_run_cc_canary(config, engine, dispatcher)
    no_mcp = tmp_path / "work" / "config" / "no_mcp.json"
    assert json.loads(no_mcp.read_text()) == {"mcpServers": {}}
    assert f"--mcp-config {no_mcp} --strict-mcp-config" in calls.read_text()
    # No fork subagents, and the variadic flag is followed by an option.
    deny = "Agent(fork),ScheduleWakeup,CronCreate,CronDelete,RemoteTrigger,Monitor,PushNotification" if mode == "prevent" else "Agent(fork)"
    assert f"--disallowedTools {deny} --mcp-config" in calls.read_text()


@pytest.mark.asyncio
async def test_the_deny_follows_the_env_it_launches_with(tmp_path, monkeypatch):
    """#5948: the lever is read once per launch. A change between two reads must
    not give the command line one mode and the env the other."""
    reads = iter(["allow"])
    monkeypatch.setattr("genesis.cc.child_env.effective_mode", lambda: next(reads, "prevent"))
    config, engine, dispatcher, calls = _setup(tmp_path, monkeypatch, _OK, 0)
    stub = tmp_path / "claude"
    stub.write_text(stub.read_text().replace('echo "$*"', 'echo "bg=$CLAUDE_CODE_DISABLE_BACKGROUND_TASKS $*"'))
    await maybe_run_cc_canary(config, engine, dispatcher)
    line = calls.read_text()
    assert line.startswith("bg="), "the stub did not record the env"
    assert ("Monitor" in line) is line.startswith("bg=1 ")


@pytest.mark.asyncio
async def test_an_unwritable_config_still_runs_without_mcp_servers(tmp_path, monkeypatch):
    # The empty config cannot be written: the canary passes it inline instead of
    # dropping --strict-mcp-config and starting the host's MCP servers.
    config, engine, dispatcher, calls = _setup(tmp_path, monkeypatch, _OK, 0)

    def refuse(*a, **k):
        raise OSError("read-only work dir")

    monkeypatch.setattr("genesis.guardian.diagnosis.atomic_write_text", refuse)
    await maybe_run_cc_canary(config, engine, dispatcher)
    assert '--mcp-config {"mcpServers": {}} --strict-mcp-config' in calls.read_text()


class _DeadChannel:
    def __init__(self) -> None:
        self.titles: list[str] = []

    async def send(self, alert) -> bool:
        self.titles.append(alert.title)
        return False


@pytest.mark.asyncio
async def test_an_alert_already_queued_counts_as_delivered(tmp_path):
    # The warning is already queued (an earlier run queued it, then could not
    # save its state). Queueing it again dedupes, and that still counts as
    # delivered, so the episode stays paged and recovery sends its all-clear.
    from genesis.guardian.alert.base import Alert, AlertSeverity
    from genesis.guardian.alert.dispatcher import AlertDispatcher
    from genesis.guardian.alert.queue import list_queued

    queue = tmp_path / "queue"
    dispatcher = AlertDispatcher([_DeadChannel()], fallback_queue_root=queue)
    alert = Alert(severity=AlertSeverity.WARNING, title="same episode", body="b")
    assert await dispatcher.send_or_queue(alert) is True
    assert await dispatcher.send_or_queue(alert) is True
    assert len(list_queued(queue)) == 1
    # Control: with no queue at all, nothing is delivered.
    assert await AlertDispatcher([_DeadChannel()]).send_or_queue(alert) is False


@pytest.mark.asyncio
async def test_a_queued_copy_from_an_earlier_episode_does_not_count(tmp_path):
    # Channels stay down through fail, recover, fail. The first warning and its
    # all-clear are both still queued, so the drain would replay them in that
    # order and end on "recovered". The new failure must not count as delivered
    # off the old warning, or it is never paged.
    from genesis.guardian.alert.base import Alert, AlertSeverity
    from genesis.guardian.alert.dispatcher import AlertDispatcher
    from genesis.guardian.alert.queue import list_queued

    queue = tmp_path / "queue"
    dispatcher = AlertDispatcher([_DeadChannel()], fallback_queue_root=queue)
    warning = Alert(severity=AlertSeverity.WARNING, title="cannot authenticate", body="b")
    all_clear = Alert(severity=AlertSeverity.INFO, title="can authenticate again", body="b")
    assert await dispatcher.send_or_queue(warning) is True
    assert await dispatcher.send_or_queue(all_clear) is True
    assert await dispatcher.send_or_queue(warning) is False
    assert [e["title"] for _, e in list_queued(queue)] == [
        "cannot authenticate",
        "can authenticate again",
    ]


@pytest.mark.asyncio
async def test_a_queued_page_counts_as_delivered(tmp_path, monkeypatch):
    # Telegram is down: the real dispatcher queues the page for the host queue
    # drain to replay. The episode is paged, so no repeat warning, and recovery
    # still sends its all-clear.
    from genesis.guardian.alert.dispatcher import AlertDispatcher
    from genesis.guardian.alert.queue import list_queued

    config, engine, _, calls = _setup(tmp_path, monkeypatch, _FAIL, 1)
    queue = tmp_path / "queue"
    channel = _DeadChannel()
    dispatcher = AlertDispatcher([channel], fallback_queue_root=queue)
    now = datetime(2026, 11, 18, 12, tzinfo=UTC)
    await maybe_run_cc_canary(config, engine, dispatcher, now=now)
    assert _state(config)["alerted"] is True
    assert [e["title"] for _, e in list_queued(queue)] == [
        "Guardian recovery brain cannot authenticate"
    ]
    await maybe_run_cc_canary(config, engine, dispatcher, now=now + timedelta(hours=24))
    # The same episode is not paged twice: no second attempt, not just a deduped one.
    assert channel.titles == ["Guardian recovery brain cannot authenticate"]
    assert _state(config)["alerted"] is True

    stub, _ = _stub(tmp_path, _OK, 0)
    config.cc.path = str(stub)
    await maybe_run_cc_canary(config, engine, dispatcher, now=now + timedelta(hours=48))
    assert _state(config)["alerted"] is False
    assert "Guardian recovery brain can authenticate again" in [
        e["title"] for _, e in list_queued(queue)
    ]


@pytest.mark.asyncio
async def test_a_page_with_no_queue_and_no_channel_is_not_counted(tmp_path, monkeypatch):
    from genesis.guardian.alert.dispatcher import AlertDispatcher

    config, engine, _, _ = _setup(tmp_path, monkeypatch, _FAIL, 1)
    dispatcher = AlertDispatcher([_DeadChannel()])
    await maybe_run_cc_canary(config, engine, dispatcher)
    assert _state(config)["alerted"] is False


@pytest.mark.asyncio
async def test_a_result_that_could_not_be_saved_is_retried_hourly_not_every_tick(
    tmp_path, monkeypatch
):
    from genesis.guardian import cc_canary

    config, engine, dispatcher, calls = _setup(tmp_path, monkeypatch, _FAIL, 1)
    real_write = cc_canary.atomic_write_text
    writes = []

    def _second_write_fails(path, text):
        writes.append(text)
        if len(writes) == 2:
            raise OSError("disk went read-only")
        real_write(path, text)

    monkeypatch.setattr(cc_canary, "atomic_write_text", _second_write_fails)
    now = datetime(2026, 11, 18, 12, tzinfo=UTC)
    await maybe_run_cc_canary(config, engine, dispatcher, now=now)
    for later in (timedelta(seconds=30), timedelta(minutes=59)):
        await maybe_run_cc_canary(config, engine, dispatcher, now=now + later)
    assert len(calls.read_text().splitlines()) == 1
    await maybe_run_cc_canary(config, engine, dispatcher, now=now + timedelta(minutes=61))
    assert len(calls.read_text().splitlines()) == 2


# --- re-run when something the canary tests changed (#4930, PR 2) ---------------
#
# These use the real clock, because the change times are real file ctimes: a stub
# binary or token file created now has ctime ~now. "base" is a last run well before
# that; a second tick at least _ATTEMPT_SPACING later but inside the interval is
# due ONLY because of a change.


def _two_ticks(tmp_path, monkeypatch, **cc):
    config, engine, dispatcher, calls = _setup(tmp_path, monkeypatch, _OK, 0, **cc)
    monkeypatch.setenv("GUARDIAN_CONFIG", str(tmp_path / "no-such-guardian.yaml"))
    real_now = datetime.now(UTC)
    return config, engine, dispatcher, calls, real_now


async def _run_twice(config, engine, dispatcher, first, second):
    await maybe_run_cc_canary(config, engine, dispatcher, now=first)
    await maybe_run_cc_canary(config, engine, dispatcher, now=second)


@pytest.mark.asyncio
async def test_a_guardian_deploy_after_the_last_run_makes_it_due(tmp_path, monkeypatch):
    config, engine, dispatcher, calls, real_now = _two_ticks(tmp_path, monkeypatch)
    base = real_now + timedelta(hours=1)  # after the stub was created
    await maybe_run_cc_canary(config, engine, dispatcher, now=base)
    (config.state_path / "deploy_state.json").write_text(
        json.dumps({"deployed_commit": "abc", "deployed_at": (base + timedelta(minutes=30)).isoformat()})
    )
    await maybe_run_cc_canary(config, engine, dispatcher, now=base + timedelta(hours=2))
    assert len(calls.read_text().splitlines()) == 2


@pytest.mark.asyncio
async def test_nothing_changed_keeps_the_interval(tmp_path, monkeypatch):
    config, engine, dispatcher, calls, real_now = _two_ticks(tmp_path, monkeypatch)
    base = real_now + timedelta(hours=1)
    (config.state_path / "deploy_state.json").write_text(
        json.dumps({"deployed_at": (base - timedelta(hours=1)).isoformat()})
    )
    await _run_twice(config, engine, dispatcher, base, base + timedelta(hours=2))
    assert len(calls.read_text().splitlines()) == 1


@pytest.mark.asyncio
async def test_a_cc_binary_changed_after_the_last_run_makes_it_due(tmp_path, monkeypatch):
    config, engine, dispatcher, calls, real_now = _two_ticks(tmp_path, monkeypatch)
    base = real_now - timedelta(hours=3)  # the stub's ctime (~now) is after this
    await _run_twice(config, engine, dispatcher, base, real_now + timedelta(minutes=1))
    assert len(calls.read_text().splitlines()) == 2


@pytest.mark.asyncio
async def test_a_bare_command_name_is_resolved_through_path(tmp_path, monkeypatch):
    config, engine, dispatcher, calls, real_now = _two_ticks(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", f"{tmp_path}:{__import__('os').environ['PATH']}")
    config.cc.path = "claude"  # the stub lives in tmp_path
    base = real_now - timedelta(hours=3)
    await _run_twice(config, engine, dispatcher, base, real_now + timedelta(minutes=1))
    assert len(calls.read_text().splitlines()) == 2


@pytest.mark.asyncio
async def test_a_token_resync_after_the_last_run_makes_it_due(tmp_path, monkeypatch):
    config, engine, dispatcher, calls, real_now = _two_ticks(tmp_path, monkeypatch)
    base = real_now + timedelta(hours=1)
    await maybe_run_cc_canary(config, engine, dispatcher, now=base)
    # ctime cannot be set; a file created now has ctime ~now, so move the clock
    # back instead: the first run happened before the token was written.
    state = config.state_path / "cc_canary.json"
    data = json.loads(state.read_text())
    data["last_run_at"] = data["attempt_at"] = (real_now - timedelta(hours=3)).isoformat()
    state.write_text(json.dumps(data))
    tok = config.state_path / "shared" / "guardian"
    tok.mkdir(parents=True)
    (tok / "cc_oauth_token.env").write_text("X=1\n")
    # The stub binary is older than the token but also after the rewritten last
    # run, so pin it: recreate nothing, and check the token alone by making the
    # binary unresolvable for this tick.
    config.cc.path = str(tmp_path / "gone")
    await maybe_run_cc_canary(config, engine, dispatcher, now=real_now + timedelta(minutes=1))
    assert json.loads(state.read_text())["last_run_at"] == (real_now + timedelta(minutes=1)).isoformat()


@pytest.mark.asyncio
async def test_a_config_change_after_the_last_run_makes_it_due(tmp_path, monkeypatch):
    config, engine, dispatcher, calls, real_now = _two_ticks(tmp_path, monkeypatch)
    state = config.state_path / "cc_canary.json"
    state.write_text(json.dumps({"last_run_at": (real_now - timedelta(hours=3)).isoformat(), "ok": True}))
    yaml_path = tmp_path / "guardian.yaml"
    yaml_path.write_text("cc:\n  model: other\n")
    monkeypatch.setenv("GUARDIAN_CONFIG", str(yaml_path))
    config.cc.path = str(tmp_path / "gone")
    await maybe_run_cc_canary(config, engine, dispatcher, now=real_now + timedelta(minutes=1))
    assert json.loads(state.read_text())["last_run_at"] == (real_now + timedelta(minutes=1)).isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ['{"deployed_at": ', '{"deployed_at": "not a time"}', "[]"])
async def test_an_unreadable_deploy_time_is_not_a_change(tmp_path, monkeypatch, body):
    # A torn read while a deploy writes the file must not start a paid run.
    config, engine, dispatcher, calls, real_now = _two_ticks(tmp_path, monkeypatch)
    base = real_now + timedelta(hours=1)
    (config.state_path / "deploy_state.json").write_text(body)
    await _run_twice(config, engine, dispatcher, base, base + timedelta(hours=2))
    assert len(calls.read_text().splitlines()) == 1


@pytest.mark.asyncio
async def test_a_deploy_time_in_the_future_is_ignored(tmp_path, monkeypatch):
    config, engine, dispatcher, calls, real_now = _two_ticks(tmp_path, monkeypatch)
    base = real_now + timedelta(hours=1)
    (config.state_path / "deploy_state.json").write_text(
        json.dumps({"deployed_at": (base + timedelta(days=30)).isoformat()})
    )
    await _run_twice(config, engine, dispatcher, base, base + timedelta(hours=2))
    assert len(calls.read_text().splitlines()) == 1


@pytest.mark.asyncio
async def test_a_change_still_respects_the_attempt_spacing(tmp_path, monkeypatch):
    config, engine, dispatcher, calls, real_now = _two_ticks(tmp_path, monkeypatch)
    base = real_now + timedelta(hours=1)
    await maybe_run_cc_canary(config, engine, dispatcher, now=base)
    (config.state_path / "deploy_state.json").write_text(
        json.dumps({"deployed_at": (base + timedelta(minutes=5)).isoformat()})
    )
    await maybe_run_cc_canary(config, engine, dispatcher, now=base + timedelta(minutes=30))
    assert len(calls.read_text().splitlines()) == 1


@pytest.mark.asyncio
async def test_a_change_triggered_run_does_not_page_a_still_failing_brain_again(tmp_path, monkeypatch):
    config, engine, dispatcher, calls = _setup(tmp_path, monkeypatch, _FAIL, 1)
    monkeypatch.setenv("GUARDIAN_CONFIG", str(tmp_path / "no-such-guardian.yaml"))
    base = datetime.now(UTC) + timedelta(hours=1)
    await maybe_run_cc_canary(config, engine, dispatcher, now=base)
    assert dispatcher.send_or_queue.await_count == 1
    (config.state_path / "deploy_state.json").write_text(
        json.dumps({"deployed_at": (base + timedelta(minutes=30)).isoformat()})
    )
    await maybe_run_cc_canary(config, engine, dispatcher, now=base + timedelta(hours=2))
    assert len(calls.read_text().splitlines()) == 2
    assert dispatcher.send_or_queue.await_count == 1
    assert _state(config)["alerted"] is True


@pytest.mark.asyncio
async def test_a_run_records_the_binary_it_ran_and_whether_the_token_existed(tmp_path, monkeypatch):
    # canary-status measures what the canary actually used, not the gateway's own
    # PATH (#5278): the resolved executable and the synced token's presence.
    config, engine, dispatcher, _ = _setup(tmp_path, monkeypatch, _OK, 0)
    tok = config.state_path / "shared" / "guardian"
    tok.mkdir(parents=True)
    (tok / "cc_oauth_token.env").write_text("X=never-read\n")
    await maybe_run_cc_canary(config, engine, dispatcher)
    state = _state(config)
    assert state["cc_binary"] == config.cc.path
    st = os.stat(config.cc.path)
    assert state["cc_binary_id"] == [os.path.realpath(config.cc.path), st.st_dev, st.st_ino]
    assert state["cc_token_present"] is True


@pytest.mark.asyncio
async def test_a_bare_name_resolves_through_the_runs_own_path(tmp_path, monkeypatch):
    config, engine, dispatcher, _ = _setup(tmp_path, monkeypatch, _OK, 0)
    stub = config.cc.path
    config.cc.path = "claude"
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    await maybe_run_cc_canary(config, engine, dispatcher)
    state = _state(config)
    assert state["cc_binary"] == stub and state["cc_token_present"] is False


@pytest.mark.asyncio
async def test_a_binary_that_does_not_resolve_is_recorded_as_none(tmp_path, monkeypatch):
    config, engine, dispatcher, _ = _setup(tmp_path, monkeypatch, _OK, 0)
    config.cc.path = str(tmp_path / "missing" / "claude")
    await maybe_run_cc_canary(config, engine, dispatcher)
    state = _state(config)
    assert state["ok"] is False and state["cc_binary"] is None


@pytest.mark.asyncio
async def test_a_timed_out_run_records_its_reason_and_binary(tmp_path, monkeypatch):
    config, engine, dispatcher, _ = _setup(tmp_path, monkeypatch, _OK, 0)
    stub = tmp_path / "claude"
    stub.write_text("#!/bin/sh\nsleep 5\n")
    monkeypatch.setattr("genesis.guardian.cc_canary._CANARY_TIMEOUT_S", 0.5)
    await maybe_run_cc_canary(config, engine, dispatcher)
    state = _state(config)
    assert state["ok"] is False and state["reason"].startswith("timed out after")
    assert state["cc_binary"] == str(stub)


@pytest.mark.asyncio
async def test_relinking_the_recorded_binary_makes_it_due(tmp_path, monkeypatch):
    # The re-run measures the binary the last run recorded, as canary-status does:
    # a link switched to an already-installed version reaches another file, which
    # counts as a change even though no ctime moved after the last run (#5278).
    config, engine, dispatcher, calls, real_now = _two_ticks(tmp_path, monkeypatch)
    stub = Path(config.cc.path)
    other = tmp_path / "versions" / "1.0"
    other.parent.mkdir()
    other.write_text(stub.read_text())
    other.chmod(0o755)
    link = tmp_path / "bin" / "claude"
    link.parent.mkdir()
    link.symlink_to(stub)
    config.cc.path = str(link)
    base = real_now + timedelta(hours=1)  # after every file above was made
    await maybe_run_cc_canary(config, engine, dispatcher, now=base)
    assert _state(config)["cc_binary"] == str(link)
    link.unlink()
    link.symlink_to(other)
    await maybe_run_cc_canary(config, engine, dispatcher, now=base + timedelta(hours=2))
    assert len(calls.read_text().splitlines()) == 2
    # The re-run recorded the new identity, so the change is spent: no hourly loop.
    await maybe_run_cc_canary(config, engine, dispatcher, now=base + timedelta(hours=4))
    assert len(calls.read_text().splitlines()) == 2


@pytest.mark.asyncio
async def test_an_unchanged_recorded_binary_keeps_the_interval(tmp_path, monkeypatch):
    config, engine, dispatcher, calls, real_now = _two_ticks(tmp_path, monkeypatch)
    link = tmp_path / "bin" / "claude"
    link.parent.mkdir()
    link.symlink_to(Path(config.cc.path))
    config.cc.path = str(link)
    base = real_now + timedelta(hours=1)
    await _run_twice(config, engine, dispatcher, base, base + timedelta(hours=2))
    assert len(calls.read_text().splitlines()) == 1


@pytest.mark.asyncio
async def test_removing_the_token_the_last_run_had_makes_it_due(tmp_path, monkeypatch):
    # canary-status reads a token present at the run and gone now as stale; the
    # re-run must start for the same change, and only once (#5281 review).
    config, engine, dispatcher, calls, real_now = _two_ticks(tmp_path, monkeypatch)
    tok = config.state_path / "shared" / "guardian"
    tok.mkdir(parents=True)
    (tok / "cc_oauth_token.env").write_text("X=1\n")
    base = real_now + timedelta(hours=1)
    await maybe_run_cc_canary(config, engine, dispatcher, now=base)
    assert _state(config)["cc_token_present"] is True
    (tok / "cc_oauth_token.env").unlink()
    await maybe_run_cc_canary(config, engine, dispatcher, now=base + timedelta(hours=2))
    assert len(calls.read_text().splitlines()) == 2
    await maybe_run_cc_canary(config, engine, dispatcher, now=base + timedelta(hours=4))
    assert len(calls.read_text().splitlines()) == 2


@pytest.mark.asyncio
async def test_with_no_recorded_binary_a_relink_still_counts(tmp_path, monkeypatch):
    # The fallback (no cc_binary recorded) walks every hop too: a new link to an
    # older installed file moves the time even though the target's ctime is old.
    config, engine, dispatcher, calls, real_now = _two_ticks(tmp_path, monkeypatch)
    stub = Path(config.cc.path)
    link = tmp_path / "bin" / "claude"
    link.parent.mkdir()
    config.cc.path = str(link)
    base = real_now - timedelta(hours=3)
    await maybe_run_cc_canary(config, engine, dispatcher, now=base)  # link missing: fails
    assert _state(config)["cc_binary"] is None
    # The last run is after the stub was made; the link is made after the run.
    time.sleep(1.1)
    last = datetime.now(UTC)
    state = config.state_path / "cc_canary.json"
    data = json.loads(state.read_text())
    data["last_run_at"] = data["attempt_at"] = last.isoformat()
    state.write_text(json.dumps(data))
    time.sleep(1.1)
    link.symlink_to(stub)  # repaired: only the link is newer than the last run
    await maybe_run_cc_canary(config, engine, dispatcher, now=last + timedelta(hours=1, minutes=5))
    assert len(calls.read_text().splitlines()) == 1
