"""The managed-turn wrap-up hook (#5933 D3, A-2): silent before the wrap-up time,
then the exact line once per agent per mark, three marks at most."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.conftest import private_module

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "hooks" / "turn_deadline_hook.py"
hook = private_module("turn_deadline_hook_under_test", SCRIPT)

DEADLINE = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
WRAPUP = DEADLINE - timedelta(minutes=30)
ENV = {hook.DEADLINE_ENV: DEADLINE.isoformat(), hook.WRAPUP_ENV: WRAPUP.isoformat()}
MAIN = (
    "{m} minutes left before this session is stopped. Stop gathering; write your final answer now."
)
HELPER = (
    "{m} minutes left before this session is stopped. Stop gathering; return your findings now."
)


def payload(agent_id=None, event="PostToolUse", session="s-1"):
    data = {"hook_event_name": event, "session_id": session, "tool_name": "Bash"}
    if agent_id:
        data["agent_id"] = agent_id
    return data


def call(tmp_path, left, agent_id=None, event="PostToolUse", env=None, session="s-1"):
    env = {**ENV, "TMPDIR": str(tmp_path)} if env is None else env
    return hook.decide(payload(agent_id, event, session), env, DEADLINE - left)


def test_silent_before_the_wrapup_time(tmp_path):
    assert call(tmp_path, timedelta(minutes=30, seconds=1)) is None
    assert not (tmp_path / "turn-deadline").exists()


def test_main_agent_gets_three_marks_once_each(tmp_path):
    assert call(tmp_path, timedelta(minutes=29, seconds=59)) == MAIN.format(m=29)
    assert call(tmp_path, timedelta(minutes=20)) is None
    assert call(tmp_path, timedelta(minutes=10)) == MAIN.format(m=10)
    assert call(tmp_path, timedelta(minutes=9)) is None
    assert call(tmp_path, timedelta(minutes=4, seconds=59)) == MAIN.format(m=4)
    assert call(tmp_path, timedelta(minutes=1)) is None
    assert call(tmp_path, timedelta(seconds=-30)) is None


def test_minutes_round_down(tmp_path):
    """AM-3: M = floor(seconds left / 60); 9 min 30 s reads 9."""
    assert call(tmp_path, timedelta(minutes=9, seconds=30)) == MAIN.format(m=9)


def test_one_call_crossing_several_marks_emits_once(tmp_path):
    assert call(tmp_path, timedelta(minutes=4)) == MAIN.format(m=4)
    assert call(tmp_path, timedelta(minutes=3)) is None
    marks = sorted(p.name for p in (tmp_path / "turn-deadline" / "s-1").iterdir())
    assert marks == ["main-m10", "main-m5", "main-wrapup"]


def test_helpers_get_their_own_text_and_marks(tmp_path):
    assert call(tmp_path, timedelta(minutes=25), agent_id="a1") == HELPER.format(m=25)
    assert call(tmp_path, timedelta(minutes=25), agent_id="a2") == HELPER.format(m=25)
    assert call(tmp_path, timedelta(minutes=25)) == MAIN.format(m=25)
    assert call(tmp_path, timedelta(minutes=24), agent_id="a1") is None


def test_marks_are_per_session(tmp_path):
    assert call(tmp_path, timedelta(minutes=25), session="s-1") == MAIN.format(m=25)
    assert call(tmp_path, timedelta(minutes=25), session="s-2") == MAIN.format(m=25)


def test_a_wrapup_at_ten_minutes_records_both_marks(tmp_path):
    """A 15-minute turn: wrap-up and the 10-minute mark are the same moment."""
    env = {
        hook.DEADLINE_ENV: DEADLINE.isoformat(),
        hook.WRAPUP_ENV: (DEADLINE - timedelta(minutes=10)).isoformat(),
        "TMPDIR": str(tmp_path),
    }
    assert call(tmp_path, timedelta(minutes=10), env=env) == MAIN.format(m=10)
    assert call(tmp_path, timedelta(minutes=8), env=env) is None


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"TMPDIR": "/nonexistent-root-for-test"},
        {hook.DEADLINE_ENV: "garbage", hook.WRAPUP_ENV: WRAPUP.isoformat()},
        {hook.DEADLINE_ENV: DEADLINE.isoformat()},
    ],
)
def test_missing_or_bad_environment_means_no_output(tmp_path, env):
    full = {**env}
    if "TMPDIR" not in env and env:
        full["TMPDIR"] = str(tmp_path)
    assert call(tmp_path, timedelta(minutes=5), env=full) is None


def test_no_tmpdir_means_no_output_and_no_shared_markers(tmp_path):
    # A fresh session id: markers left anywhere by an earlier run cannot answer
    # "already marked" and make a shared-/tmp fallback look silent.
    import uuid

    env = {k: v for k, v in ENV.items()}
    assert call(tmp_path, timedelta(minutes=5), env=env, session=uuid.uuid4().hex) is None


def test_unsafe_ids_are_not_used_as_paths(tmp_path):
    assert call(tmp_path, timedelta(minutes=5), agent_id="../../x") is None
    assert call(tmp_path, timedelta(minutes=5), session="../evil") is None
    assert not (tmp_path.parent / "evil").exists()


def _run(env_extra, stdin):
    env = {k: v for k, v in os.environ.items() if k not in (hook.DEADLINE_ENV, hook.WRAPUP_ENV)}
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure"])
def test_script_emits_through_the_bounded_writer(tmp_path, event):
    now = datetime.now(UTC)
    env = {
        hook.DEADLINE_ENV: (now + timedelta(minutes=20, seconds=30)).isoformat(),
        hook.WRAPUP_ENV: (now - timedelta(minutes=1)).isoformat(),
        "TMPDIR": str(tmp_path),
    }
    out = _run(env, json.dumps(payload(event=event)))
    assert out.returncode == 0
    data = json.loads(out.stdout)
    assert data["hookSpecificOutput"]["hookEventName"] == event
    assert data["hookSpecificOutput"]["additionalContext"] == MAIN.format(m=20)


def test_script_is_silent_and_exits_zero_on_garbage(tmp_path):
    out = _run({"TMPDIR": str(tmp_path)}, "not json at all")
    assert out.returncode == 0 and out.stdout == ""
    out = _run({hook.DEADLINE_ENV: "x", hook.WRAPUP_ENV: "y", "TMPDIR": str(tmp_path)}, "{}")
    assert out.returncode == 0 and out.stdout == ""


def test_a_failed_later_mark_keeps_the_line_for_marks_already_made(tmp_path, monkeypatch):
    """N2: a write error on one mark must not swallow the line the call earned."""
    real_open = os.open

    def flaky(path, *args, **kwargs):
        if str(path).endswith("main-m5"):
            raise OSError(28, "No space left on device")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(hook.os, "open", flaky)
    assert call(tmp_path, timedelta(minutes=4)) == MAIN.format(m=4)


def test_concurrent_calls_emit_once_per_agent_per_mark(tmp_path):
    """A-2: parallel tool calls from two agents race only on exclusive creates."""
    from concurrent.futures import ThreadPoolExecutor

    jobs = [agent for agent in ("main", "h1") for _ in range(16)]
    with ThreadPoolExecutor(max_workers=16) as pool:
        lines = list(
            pool.map(
                lambda agent: call(
                    tmp_path, timedelta(minutes=20), agent_id=None if agent == "main" else agent
                ),
                jobs,
            )
        )
    assert sorted(line for line in lines if line) == sorted(
        [MAIN.format(m=20), HELPER.format(m=20)]
    )
