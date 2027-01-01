"""The dispatched-session env pins, and the lock that keeps every spawn site on them.

Every module that marks a child as Genesis-dispatched (``GENESIS_CC_SESSION``
set to ``"1"``) builds that child's env by hand from ``os.environ``. A new spawn
site that forgets the shared pins would silently let a server-side rollout turn
function hooks on in background sessions, so the lock enumerates the sites
from the source rather than naming the ones known today.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from genesis.cc import child_env
from genesis.cc.child_env import (
    FORK_DENY_ENTRY,
    FUNCTION_HOOKS_ENV,
    NO_FUTURE_TURNS,
    SINGLE_TURN_ENV,
    UPDATE_SHELL_ENV,
    pin_dispatched_env,
)
from genesis.cc.headless_background_config import ENV_VAR

SRC = Path(__file__).resolve().parents[2] / "src" / "genesis"


@pytest.fixture
def mode(request, monkeypatch):
    """The headless_background lever, set through its variable."""
    monkeypatch.setenv(ENV_VAR, request.param)
    return request.param


SEVEN = (FORK_DENY_ENTRY, *NO_FUTURE_TURNS)


@pytest.mark.parametrize("mode", ["prevent", "allow"], indirect=True)
def test_pin_sets_function_hooks_off_over_an_inherited_opt_in(mode):
    env = {FUNCTION_HOOKS_ENV: "1", "HOME": "/h"}
    assert pin_dispatched_env(env) is env
    one_turn = SINGLE_TURN_ENV if mode == "prevent" else {}
    assert env == {FUNCTION_HOOKS_ENV: "0", "HOME": "/h", **one_turn}


def test_the_shared_values_are_the_measured_ones():
    """A2: the names and values the spec decided; a change here is a spec change."""
    assert SINGLE_TURN_ENV == {
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        "CLAUDE_CODE_DISABLE_WORKFLOWS": "1",
        "BASH_MAX_TIMEOUT_MS": "7200000",
    }
    assert NO_FUTURE_TURNS == (
        "ScheduleWakeup", "CronCreate", "CronDelete", "RemoteTrigger", "Monitor", "PushNotification",
    )
    assert FORK_DENY_ENTRY == "Agent(fork)"
    assert UPDATE_SHELL_ENV == {"BASH_DEFAULT_TIMEOUT_MS": "7200000", "BASH_MAX_TIMEOUT_MS": "7200000"}


@pytest.mark.parametrize("mode", ["prevent", "allow"], indirect=True)
def test_headless_deny_follows_the_lever(mode):
    assert child_env.headless_deny() == (SEVEN if mode == "prevent" else (FORK_DENY_ENTRY,))
    assert child_env.single_turn_env() == (SINGLE_TURN_ENV if mode == "prevent" else {})


def test_deny_for_reads_the_pins_never_the_lever(monkeypatch):
    """AM-7: one read of the lever decides a launch's env and its deny."""
    monkeypatch.setenv(ENV_VAR, "allow")
    assert child_env.deny_for({**SINGLE_TURN_ENV, "GH_TOKEN": ""}) == SEVEN
    monkeypatch.setenv(ENV_VAR, "prevent")
    assert child_env.deny_for({"GH_TOKEN": ""}) == (FORK_DENY_ENTRY,)
    # Every assignment, with its value: a managed turn's workflow pin alone is not one turn.
    assert child_env.deny_for({"CLAUDE_CODE_DISABLE_WORKFLOWS": "1"}) == (FORK_DENY_ENTRY,)
    assert child_env.deny_for({**SINGLE_TURN_ENV, "BASH_MAX_TIMEOUT_MS": "1"}) == (FORK_DENY_ENTRY,)
    assert child_env.deny_for(None) == (FORK_DENY_ENTRY,)
    assert child_env.deny_for({}) == (FORK_DENY_ENTRY,)


def test_without_single_turn_removes_exactly_those_names():
    env = {**SINGLE_TURN_ENV, **UPDATE_SHELL_ENV, "HOME": "/h", FUNCTION_HOOKS_ENV: "0"}
    out = child_env.without_single_turn(env)
    assert out == {"BASH_DEFAULT_TIMEOUT_MS": "7200000", "HOME": "/h", FUNCTION_HOOKS_ENV: "0"}
    assert env["CLAUDE_CODE_DISABLE_WORKFLOWS"] == "1", "a copy, never the caller's mapping"


def test_the_lever_is_read_from_the_building_process_not_the_child_env(monkeypatch):
    """A1: a child env that names the variable does not choose the mode."""
    monkeypatch.delenv(ENV_VAR, raising=False)
    env = pin_dispatched_env({ENV_VAR: "allow"})
    assert {k: env[k] for k in SINGLE_TURN_ENV} == SINGLE_TURN_ENV


def test_pin_writes_off_when_nothing_was_inherited():
    assert pin_dispatched_env({})[FUNCTION_HOOKS_ENV] == "0"


def _names_claude(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value == "claude" or node.value.endswith("/claude")
    if isinstance(node, ast.Name):
        return "claude" in node.id.lower()
    if isinstance(node, ast.Attribute):
        return "claude" in node.attr.lower()
    return False


def _spawns_a_session(tree: ast.AST) -> bool:
    """True when the module builds a `claude -p` argv: a list or tuple whose first
    element names claude and which carries "-p". A `claude --version` probe is not
    a session and does not match."""
    return any(
        isinstance(node, (ast.List, ast.Tuple))
        and node.elts
        and _names_claude(node.elts[0])
        and any(isinstance(e, ast.Constant) and e.value == "-p" for e in node.elts[1:])
        for node in ast.walk(tree)
    )


_CC_FLAGS = {"--output-format", "--dangerously-skip-permissions", "--max-turns", "--model"}


def _text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value for v in node.values if isinstance(v, ast.Constant))
    return None


def _carries_cc_flags(tree: ast.AST) -> bool:
    """True when the module builds a print-mode argv or command string by
    Claude Code's own flags, whatever the binary is called (`cc_path`, a remote
    path): a list with "-p" plus one of the flags, or an f-string holding both
    (review: two sites were invisible to the name-based match)."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            vals = {_text(e) for e in node.elts}
            if "-p" in vals and vals & _CC_FLAGS:
                return True
        if isinstance(node, ast.JoinedStr):
            text = _text(node) or ""
            if " -p" in text and any(f in text for f in _CC_FLAGS):
                return True
    return False


def _marks_dispatched(tree: ast.AST) -> bool:
    """True when the module assigns "1" to a GENESIS_CC_SESSION subscript."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.slice, ast.Constant)
                and target.slice.value == "GENESIS_CC_SESSION"
                and isinstance(node.value, ast.Constant)
                and node.value.value == "1"
            ):
                return True
    return False


def _calls_pin(tree: ast.AST) -> bool:
    """A pin_dispatched_env call, or a use of FUNCTION_HOOKS_ENV (the remote
    command sets it as a shell assignment)."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
            if name == "pin_dispatched_env":
                return True
        if isinstance(node, ast.Name) and node.id == "FUNCTION_HOOKS_ENV":
            return True
    return False


def _calls_checkout_admission(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Call)
        and getattr(node.func, "attr", getattr(node.func, "id", None))
        in {"admit_launch", "checkout_admission"}
        for node in ast.walk(tree)
    )


_PRE_EXEC_RESIDUAL = "reads nothing from the checkout before exec; claude's own post-exec reads are the stated #2712 residual"
_ADMISSION_EXEMPT: dict[str, str] = {
    "dashboard/routes/updates.py": (
        "its update.sh subprocess takes the exclusive checkout lock; a shared hold here "
        "would deadlock the deploy"
    ),
    "guardian/diagnosis.py": "Claude Code runs on the host VM, not this container checkout",
    "guardian/cc_canary.py": "Claude Code runs on the host VM, not this container checkout",
    "modules/external/ipc.py": (
        "SSH Claude reads remote files, and the stdio adapter runs a configured external command"
    ),
    "session_awareness/headless.py": _PRE_EXEC_RESIDUAL,
    "experimentation/cc_router.py": _PRE_EXEC_RESIDUAL,
}


# Modules the flag-based match finds that start another vendor's CLI, never
# Claude Code. The match is deliberately blind to the binary's name, so a CLI
# whose print mode shares Claude Code's flag spellings is found too; it is
# named here, with why, rather than hidden from the match.
_NOT_CLAUDE: dict[str, str] = {
    "util/agy_cli.py": (
        "starts the Antigravity CLI, whose own print-mode flags are -p, --model and "
        "--output-format; no Claude Code variable reaches it (its environment is a fixed "
        "allow-list), and it reads nothing from the checkout before exec (a scratch workspace)"
    ),
}


def _matches(tree: ast.AST) -> bool:
    return _spawns_a_session(tree) or _carries_cc_flags(tree) or _marks_dispatched(tree)


def _spawn_sites() -> list[Path]:
    sites = []
    for p in SRC.rglob("*.py"):
        if p.relative_to(SRC).as_posix() in _NOT_CLAUDE:
            continue
        if _matches(ast.parse(p.read_text(), str(p))):
            sites.append(p)
    return sorted(sites)


def test_each_module_named_as_not_claude_is_still_found_by_the_match():
    """An entry the match no longer finds is stale: remove it, so it cannot
    hide a later Claude launch added to the same file."""
    stale = [
        rel
        for rel in _NOT_CLAUDE
        if not (SRC / rel).is_file() or not _matches(ast.parse((SRC / rel).read_text()))
    ]
    assert stale == [], stale


def test_the_enumeration_finds_the_known_spawn_sites():
    """Guard the guard: if the AST match stopped matching, the lock below would
    pass on an empty population. The population is found three ways (a `claude -p`
    argv, Claude Code's own flags in an argv or command string, or the
    dispatched marker), because no single one sees every site.
    None sees a command whose binary and flags all arrive in variables at run
    time, so this is a floor on the population, not a proof of it."""
    names = {p.relative_to(SRC).as_posix() for p in _spawn_sites()}
    assert {
        "cc/invoker.py",
        "session_awareness/headless.py",
        "experimentation/cc_router.py",
        "dashboard/routes/updates.py",
        "guardian/diagnosis.py",
        "guardian/cc_canary.py",
        "modules/external/ipc.py",
    } <= names, names


def test_every_dispatched_spawn_site_applies_the_pins():
    missing = [
        p.relative_to(SRC).as_posix()
        for p in _spawn_sites()
        if not _calls_pin(ast.parse(p.read_text(), str(p)))
    ]
    assert not missing, (
        "these modules start a claude session but do not call "
        f"genesis.cc.child_env.pin_dispatched_env on its env: {missing}"
    )


def test_every_in_container_spawn_site_takes_checkout_admission():
    sites = {p.relative_to(SRC).as_posix(): p for p in _spawn_sites()}
    assert set(_ADMISSION_EXEMPT) <= set(sites)
    missing = [
        name for name, path in sites.items()
        if name not in _ADMISSION_EXEMPT
        and not _calls_checkout_admission(ast.parse(path.read_text(), str(path)))
    ]
    assert not missing, f"these in-container Claude spawn sites do not take checkout admission: {missing}; exemptions: {_ADMISSION_EXEMPT}"


def test_the_update_orchestrator_script_pins_its_sessions():
    """The orchestrator is a generated script that runs outside genesis, so it
    cannot import the helper and carries its own copy of the pin. Rendered and
    compiled here so the copy cannot drift out of its spawn call unnoticed."""
    import string

    from genesis.dashboard.routes import updates

    fields = {f for _, f, _, _ in string.Formatter().parse(updates._ORCHESTRATOR_TEMPLATE) if f}
    rendered = updates._ORCHESTRATOR_TEMPLATE.format(**{f: "x" for f in fields})
    tree = ast.parse(rendered)
    [spawn] = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "spawn_cc"]
    src = ast.unparse(spawn)
    assert "'CLAUDE_CODE_ENABLE_FUNCTION_HOOKS': '0'" in src, src
    assert "env=env" in src, src


def test_the_detached_update_session_is_pinned(monkeypatch, tmp_path, updates_sandbox):
    from genesis.dashboard.routes import updates

    captured = {}

    class _Proc:
        pid = 1

    def fake_popen(cmd, **kw):
        captured.update(kw)
        return _Proc()

    monkeypatch.setattr(updates, "_HOME", tmp_path)
    monkeypatch.setattr(updates.subprocess, "Popen", fake_popen)
    monkeypatch.setenv(FUNCTION_HOOKS_ENV, "1")
    updates._spawn_detached_cc("p", "haiku")
    assert captured["env"][FUNCTION_HOOKS_ENV] == "0"


# ── No copy of the shared values where child_env cannot be imported (A5, AM-6) ──
#
# The remote-module command and the generated update script take their values
# from child_env when their text is written. A copy written into either source
# would keep working while the shared list moved on, so no string constant in
# those sources may contain one of the names. A copy would most likely sit
# inside a longer string (ipc.py builds its command from f-string pieces), so
# the match is a substring one. Comments are not string constants; docstrings
# are, and they are scanned too.

_BANNED = (*SINGLE_TURN_ENV, *UPDATE_SHELL_ENV, FORK_DENY_ENTRY, *NO_FUTURE_TURNS)


def _copied_names(source: str) -> list[tuple[str, str]]:
    """(name, string constant) for every string constant in ``source`` that
    contains a banned name. f-string pieces are string constants to ``ast``."""
    hits = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            hits.extend((name, node.value) for name in _BANNED if name in node.value)
    return hits


def _rendered_template_on_placeholders() -> str:
    import string

    from genesis.dashboard.routes import updates

    template = updates._ORCHESTRATOR_TEMPLATE
    fields = {f for _, f, _, _ in string.Formatter().parse(template) if f}
    return template.format(**dict.fromkeys(fields, "<SUBST>"))


def test_the_copy_scan_catches_the_shapes_a_copy_would_take():
    """Guard the guard: each spelling a copy could take is found."""
    for planted in (
        'X = "CLAUDE_CODE_DISABLE_WORKFLOWS"\n',
        'cmd = f"A=1 CLAUDE_CODE_DISABLE_BACKGROUND_TASKS={v} claude -p"\n',
        "deny = 'Agent(fork),Monitor'\n",
        'env = {"BASH_DEFAULT_TIMEOUT_MS": "7200000"}\n',
        'def f():\n    """Denies PushNotification."""\n',
    ):
        assert _copied_names(planted), planted
    assert not _copied_names("# a comment naming Monitor and Agent(fork)\nx = 1\n")


@pytest.mark.parametrize("rel", ["dashboard/routes/updates.py", "modules/external/ipc.py"])
def test_no_copy_of_the_shared_values_in_the_sources(rel):
    assert _copied_names((SRC / rel).read_text()) == []


def test_no_copy_of_the_shared_values_in_the_rendered_update_script():
    rendered = _rendered_template_on_placeholders()
    assert "SINGLE_TURN_ENV = '<SUBST>'" in rendered, "the template no longer takes the value"
    assert _copied_names(rendered) == []


def test_the_update_default_limit_lives_only_in_child_env():
    """AM-2: no other source sets the default limit (every other launch keeps
    Claude Code's 2-minute default)."""
    owners = sorted(
        p.relative_to(SRC).as_posix()
        for p in SRC.rglob("*.py")
        if any(
            isinstance(n, ast.Constant) and isinstance(n.value, str) and "BASH_DEFAULT_TIMEOUT_MS" in n.value
            for n in ast.walk(ast.parse(p.read_text(), str(p)))
        )
    )
    assert owners == ["cc/child_env.py"], owners
