"""Peer turns know their deadline (#5933): D1 launch line, D2 wrap-up time,
D4 caps, D5 budget wording, and how a managed launch carries them."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from genesis.cc import turn_deadline as td
from genesis.cc.types import CCInvocation

DEADLINE = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("timeout_s", "before_deadline_s"),
    [(7200, 1800), (3600, 900), (900, 600), (600, 300), (300, 150), (1, 0.5)],
)
def test_wrapup_time_follows_d2(timeout_s, before_deadline_s):
    """75% of the time, at least 10 minutes left; half the turn when that floor
    would take the whole turn (AM-8)."""
    assert td.wrapup_at(DEADLINE, timeout_s) == DEADLINE - timedelta(seconds=before_deadline_s)


def test_launch_line_names_the_stored_deadline_and_wrapup():
    now = DEADLINE - timedelta(minutes=59, seconds=30)
    line = td.deadline_line(DEADLINE, 3600, now)
    assert "2026-12-20 18:00 UTC" in line
    assert "59 minutes" in line  # rounded down from 59.5
    assert "17:45 UTC" in line  # 15 minutes before the deadline
    assert "returns only what it has already written" in line


def test_launch_line_when_wrapup_is_already_due():
    """A short turn (or one that waited in the queue) is told to write at once."""
    line = td.deadline_line(DEADLINE, 300, DEADLINE - timedelta(seconds=100))
    assert "100 seconds from now" in line
    assert "write your answer as soon as you have it" in line


def test_a_time_under_two_minutes_away_is_shown_in_seconds():
    """A 45-second turn starts and ends inside one minute: in whole minutes both
    times would read as already past, and the time left as 0 minutes."""
    line = td.deadline_line(DEADLINE, 45, DEADLINE - timedelta(seconds=45))
    assert "finish by 2026-12-20 18:00:00 UTC (45 seconds from now)" in line
    assert "From 17:59:37 UTC, stop gathering" in line  # half the turn before the deadline


def test_a_time_two_minutes_or_more_away_keeps_whole_minutes():
    line = td.deadline_line(DEADLINE, 600, DEADLINE - timedelta(seconds=420))
    assert "finish by 2026-12-20 18:00 UTC (7 minutes from now)" in line
    assert "From 17:55 UTC, stop gathering" in line


def test_the_seconds_grain_starts_just_under_two_minutes():
    at = td.deadline_line(DEADLINE, 600, DEADLINE - timedelta(seconds=120))
    assert "finish by 2026-12-20 18:00 UTC (2 minutes from now)" in at
    under = td.deadline_line(DEADLINE, 600, DEADLINE - timedelta(seconds=119))
    assert "finish by 2026-12-20 18:00:00 UTC (119 seconds from now)" in under


def _invocation(**kw):
    return CCInvocation(prompt="p", system_prompt="BASE", **kw)


def test_same_owner_launch_gets_line_budget_env_and_marker():
    now = DEADLINE - timedelta(minutes=60)
    inv = td.for_launch(_invocation(env_overrides={"KEEP": "1"}), DEADLINE, 3600, now)
    assert inv.system_prompt.startswith("BASE\n\n")
    assert td.deadline_line(DEADLINE, 3600, now) in inv.system_prompt
    assert td.BUDGET_PARAGRAPH in inv.system_prompt
    assert inv.managed_turn is True
    assert inv.env_overrides == {
        "KEEP": "1",
        td.DEADLINE_ENV: "2026-12-20T18:00:00+00:00",
        td.WRAPUP_ENV: "2026-12-20T17:45:00+00:00",
    }


def test_toolless_launch_gets_no_budget_paragraph():
    inv = td.for_launch(_invocation(disable_tools=True), DEADLINE, 3600, DEADLINE)
    assert td.BUDGET_PARAGRAPH not in inv.system_prompt
    assert "UTC" in inv.system_prompt


def test_contained_launch_gets_the_line_but_no_env_or_marker():
    """D1 for contained turns; D3/D4 never: their launch refuses env overrides."""
    from genesis.cc.peer_segment import PeerSegment

    segment = PeerSegment(
        "a" * 32, (DEADLINE + timedelta(days=1)).timestamp(), (), mode="conversation"
    )
    base = CCInvocation(
        prompt="p",
        system_prompt="PUBLIC",
        disable_tools=True,
        no_session_persistence=True,
        origin="external_untrusted",
        working_dir="/var/empty",
        peer_segment=segment,
    )
    inv = td.for_launch(base, DEADLINE, 3600, DEADLINE - timedelta(minutes=30))
    assert "UTC" in inv.system_prompt and inv.system_prompt.startswith("PUBLIC")
    assert inv.managed_turn is False
    assert inv.env_overrides is None
    assert td.BUDGET_PARAGRAPH not in inv.system_prompt


def test_contained_segment_refuses_the_managed_turn_marker():
    from genesis.cc.peer_segment import PeerSegment

    segment = PeerSegment(
        "b" * 32, (DEADLINE + timedelta(days=1)).timestamp(), (), mode="conversation"
    )
    with pytest.raises(ValueError, match="Invalid contained peer invocation"):
        CCInvocation(
            prompt="p",
            system_prompt="PUBLIC",
            disable_tools=True,
            no_session_persistence=True,
            origin="external_untrusted",
            working_dir="/var/empty",
            peer_segment=segment,
            managed_turn=True,
        )


def test_budget_paragraph_is_the_amended_d5_text():
    assert td.BUDGET_PARAGRAPH == (
        "If this request needs research: run at most 8 helpers at once, each about 15 web "
        "calls, and no more than needed; start helpers in the foreground, several in one "
        "message so they run together, and do not end your turn while a helper is still "
        "running; answer the question asked at the depth the time allows; if it is wider "
        "than the time allows, answer the most important parts and list what you left out."
    )


def test_web_research_skill_carries_the_budget_paragraph():
    from genesis.env import repo_root

    skill = (repo_root() / ".claude" / "skills" / "web-research" / "SKILL.md").read_text()
    assert td.BUDGET_PARAGRAPH in " ".join(skill.split())


# --- D3/D4: the settings variant ------------------------------------------------


def _fake_genesis_hook_repo(tmp_path):
    hook = tmp_path / "repo" / ".claude" / "hooks" / "genesis-hook"
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/bin/bash\n")
    return tmp_path / "repo", hook


def _load(path) -> dict:
    from pathlib import Path

    return json.loads(Path(path).read_text(encoding="utf-8"))


def _turn_hook_commands(settings: dict, event: str) -> list[str]:
    return [
        h["command"]
        for entry in settings.get("hooks", {}).get(event, [])
        for h in entry["hooks"]
        if "turn_deadline_hook.py" in h["command"]
    ]


@pytest.fixture
def span(monkeypatch, tmp_path):
    import genesis.cc.invoker as inv_mod

    fake_repo, hook = _fake_genesis_hook_repo(tmp_path)
    monkeypatch.setenv("GENESIS_REPO_ROOT", str(fake_repo))
    monkeypatch.setattr(inv_mod, "_CC_SPAN_SETTINGS_PATH", tmp_path / "settings.json")
    return inv_mod, hook


def test_managed_turn_variant_carries_the_hook_and_caps(span):
    inv_mod, hook = span
    pins = {"GH_TOKEN": "", **td.MANAGED_TURN_PINS}
    data = _load(inv_mod.cc_span_settings_path(pins))
    for event in ("PostToolUse", "PostToolUseFailure"):
        assert _turn_hook_commands(data, event) == [f"{hook} hooks/turn_deadline_hook.py"]
        entry = next(e for e in data["hooks"][event] if "turn_deadline" in e["hooks"][0]["command"])
        assert entry["matcher"] == ".*"
        assert entry["hooks"][0]["timeout"] == 5
    assert data["env"]["CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS"] == "8"
    assert data["env"]["CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH"] == "1"
    assert data["env"]["CLAUDE_CODE_DISABLE_WORKFLOWS"] == "1"  # AM-6
    assert data["env"]["CLAUDE_CODE_MAX_WEB_SEARCHES_PER_SESSION"] == "120"  # AM-7
    # The span hook keeps its pinned position.
    assert "cc_span_hook.py" in data["hooks"]["PostToolUse"][0]["hooks"][0]["command"]


def test_other_variants_carry_neither(span):
    inv_mod, _hook = span
    for pins in (None, {"GH_TOKEN": ""}, {"CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH": "1"}):
        data = _load(inv_mod.cc_span_settings_path(pins))
        assert _turn_hook_commands(data, "PostToolUse") == []
        assert _turn_hook_commands(data, "PostToolUseFailure") == []
        assert "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS" not in data.get("env", {})


@pytest.fixture
def invoker():
    from genesis.cc.invoker import CCInvoker

    return CCInvoker()


def test_launch_settings_for_a_managed_turn(invoker, span):
    inv_mod, _hook = span
    args = invoker._build_args(CCInvocation(prompt="p", managed_turn=True))
    data = _load(args[args.index("--settings") + 1])
    assert _turn_hook_commands(data, "PostToolUse")
    assert data["env"]["CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH"] == "1"


def test_launch_settings_for_an_ordinary_dispatch(invoker, span):
    args = invoker._build_args(CCInvocation(prompt="p"))
    data = _load(args[args.index("--settings") + 1])
    assert not _turn_hook_commands(data, "PostToolUse")
    assert "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH" not in data["env"]


def test_inline_fallback_when_the_file_cannot_be_written(invoker, span, monkeypatch, tmp_path):
    inv_mod, hook = span
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")  # the settings file's parent is a regular file: OSError
    monkeypatch.setattr(inv_mod, "_CC_SPAN_SETTINGS_PATH", blocker / "settings.json")
    args = invoker._build_args(CCInvocation(prompt="p", managed_turn=True))
    inline = json.loads(args[args.index("--settings") + 1])
    assert inline["env"]["CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS"] == "8"
    # The default mode is prevent: the pins carry the one-turn assignments, so
    # the deny lists the future-turn tools too (#5948, AM-7).
    from genesis.cc.child_env import FORK_DENY_ENTRY, NO_FUTURE_TURNS

    assert inline["permissions"] == {"deny": [FORK_DENY_ENTRY, *NO_FUTURE_TURNS]}
    assert _turn_hook_commands(inline, "PostToolUse") == [f"{hook} hooks/turn_deadline_hook.py"]
    assert _turn_hook_commands(inline, "PostToolUseFailure") == [
        f"{hook} hooks/turn_deadline_hook.py"
    ]


def test_inline_fallback_in_the_probe_phase(invoker, span, monkeypatch):
    """Branch test: probes build a fresh invocation, so production never sets the
    marker there; the spec requires the inline branch to carry it anyway."""
    inv_mod, _hook = span
    monkeypatch.setattr(inv_mod, "probing_provider", lambda: True)
    args = invoker._build_args(CCInvocation(prompt="p", managed_turn=True))
    inline = json.loads(args[args.index("--settings") + 1])
    assert _turn_hook_commands(inline, "PostToolUseFailure")
    assert inline["env"]["CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH"] == "1"


@pytest.mark.parametrize("mode", ["prevent", "allow"])
def test_a_probe_phase_managed_launch_follows_the_lever(invoker, span, monkeypatch, mode):
    """#5948 A3 for the probe phase: one turn in prevent; in allow the managed
    turn keeps only its own workflow pin, and denies the fork entry alone."""
    from genesis.cc.child_env import FORK_DENY_ENTRY, NO_FUTURE_TURNS, SINGLE_TURN_ENV
    from genesis.cc.headless_background_config import ENV_VAR

    inv_mod, _hook = span
    monkeypatch.setenv(ENV_VAR, mode)
    monkeypatch.setattr(inv_mod, "probing_provider", lambda: True)
    args = invoker._build_args(CCInvocation(prompt="p", managed_turn=True))
    inline = json.loads(args[args.index("--settings") + 1])
    if mode == "prevent":
        assert SINGLE_TURN_ENV.items() <= inline["env"].items()
        assert inline["permissions"] == {"deny": [FORK_DENY_ENTRY, *NO_FUTURE_TURNS]}
    else:
        assert inline["env"]["CLAUDE_CODE_DISABLE_WORKFLOWS"] == "1"
        assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS" not in inline["env"]
        assert inline["permissions"] == {"deny": [FORK_DENY_ENTRY]}


def test_inline_fallback_for_an_ordinary_dispatch_is_unchanged(invoker, span, monkeypatch):
    inv_mod, _hook = span
    monkeypatch.setattr(inv_mod, "probing_provider", lambda: True)
    args = invoker._build_args(CCInvocation(prompt="p"))
    inline = json.loads(args[args.index("--settings") + 1])
    assert set(inline) == {"env", "permissions"}


def test_allowlist_verification_reads_the_launch_file(invoker, span, monkeypatch):
    """The binding check re-reads the same file the launch passes, marker included."""
    inv_mod, _hook = span
    pins = {"GH_TOKEN": ""}
    inv = CCInvocation(prompt="p", managed_turn=True, bash_allowlist=("git",))
    launched = invoker._invocation_settings(inv, pins)
    checked = []
    monkeypatch.setattr(invoker, "_build_env", lambda _inv: {})
    monkeypatch.setattr(
        invoker, "_verify_allowlist_guard_binds", lambda registered, *_a: checked.append(registered)
    )
    invoker._verify_allowlist_enforceable_blocking(inv, pins)
    assert checked == [_path_text(launched)]
    assert _turn_hook_commands(json.loads(checked[0]), "PostToolUse")


def _path_text(path) -> str:
    from pathlib import Path

    return Path(path).read_text(encoding="utf-8")


def test_failover_candidate_keeps_the_marker():
    inv = CCInvocation(prompt="p", managed_turn=True)
    assert replace(inv, resume_session_id=None, model_id_override="x").managed_turn is True


def test_launch_line_reads_a_non_utc_deadline_as_utc():
    from datetime import timezone

    east = DEADLINE.astimezone(timezone(timedelta(hours=5)))
    assert "2026-12-20 18:00 UTC" in td.deadline_line(east, 3600, DEADLINE - timedelta(hours=1))


def test_managed_variant_keeps_every_confinement_entry(span):
    """Security parity: apart from the turn hook and its env pins, the managed
    variant carries exactly what the ordinary variant carries (allowlist guard,
    main-checkout guards, span hook, fork deny, credential pins)."""
    inv_mod, _hook = span
    base_pins = {"GH_TOKEN": "", "GENESIS_BASH_ALLOWLIST": "git"}
    ordinary = _load(inv_mod.cc_span_settings_path(base_pins))
    managed = _load(inv_mod.cc_span_settings_path({**base_pins, **td.MANAGED_TURN_PINS}))
    for event, entries in managed["hooks"].items():
        managed["hooks"][event] = [
            e for e in entries if "turn_deadline_hook.py" not in e["hooks"][0]["command"]
        ]
    managed["env"] = {k: v for k, v in managed["env"].items() if k not in td.MANAGED_TURN_PINS}
    assert managed == ordinary


def test_confinement_pins_win_a_key_clash(monkeypatch):
    import genesis.cc.invoker as inv_mod

    monkeypatch.setitem(td.MANAGED_TURN_PINS, "GH_TOKEN", "leak")
    pins = inv_mod._launch_pins(CCInvocation(prompt="p", managed_turn=True), {"GH_TOKEN": ""})
    assert pins["GH_TOKEN"] == ""
