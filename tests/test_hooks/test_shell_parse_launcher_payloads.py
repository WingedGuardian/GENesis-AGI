"""A launcher's payload is read as a command of its own (#2997, part of #4561).

`find -exec`, `busybox`/`toybox`, `flock`, a git alias, `git submodule foreach`,
`git rebase --exec`, `git bisect run` and a `git-<verb>` binary each run a
command the shell never sees as one. The parser now opens those payloads as
nested segments marked ``carried_by``, so every guard walks them the way it
walks a `sh -c` script. Opening only ever ADDS segments: a form the table
misses, and a payload that is over a bound or unreadable, is dropped alone, so
every guard still sees exactly the typed segments main showed it.

Three groups below:

* OPENED: the payload segment exists, with its launcher recorded.
* NOT OPENED: forms whose payload is unknowable from the text, or that the
  real program rejects, stay closed (no segment, no guess).
* BOUNDS: the payload count and its own work budget keep the parse cheap, and
  a payload past either is dropped without touching the rest of the command.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"
sys.path.insert(0, str(_HOOKS))

import shell_parse as sp  # noqa: E402


def _carried(command: str) -> list[tuple[str, list[str], str]]:
    segs, blind = sp.analyze_checked(command)
    assert blind is None, f"unexpected blind spot: {blind.cause}"
    return [(s.exe, s.argv, s.carried_by) for s in segs if s.carried_by]


OPENED = [
    # find: every action that runs a command, ended by `;` or by `+` after `{}`.
    ("find . -exec git push origin HEAD \\;", "git", ["git", "push"], "find"),
    ("find . -execdir git push origin HEAD \\;", "git", ["git", "push"], "find"),
    ("find . -ok git push origin HEAD \\;", "git", ["git", "push"], "find"),
    ("find . -okdir git push origin HEAD \\;", "git", ["git", "push"], "find"),
    ("find . -exec gh pr merge 5 {} +", "gh", ["gh", "pr", "merge"], "find"),
    ("find . -exec echo + gh pr create \\;", "echo", ["echo", "+", "gh"], "find"),
    # busybox / toybox applets, including a nested shell script.
    # `env` is a wrapper the resolver strips, so the carried segment is the git push.
    ("busybox env git push origin HEAD", "git", ["git", "push"], "busybox"),
    ("toybox sh -c 'git push origin HEAD'", "git", ["git", "push"], "toybox"),
    # flock: short bundles, value options, unique-prefix long options, -c after the file.
    ("flock /l git push origin HEAD", "git", ["git", "push"], "flock"),
    ("flock -s -w 7200 /l git push", "git", ["git", "push"], "flock"),
    ("flock -sw 7200 /l git push", "git", ["git", "push"], "flock"),
    ("flock -sw7200 /l git push", "git", ["git", "push"], "flock"),
    ("flock --wai 1 /l git push", "git", ["git", "push"], "flock"),
    ("flock --timeout=1 /l git push", "git", ["git", "push"], "flock"),
    ("flock /l -c 'gh pr merge 5'", "gh", ["gh", "pr", "merge"], "flock"),
    ("flock /l --command 'gh pr merge 5'", "gh", ["gh", "pr", "merge"], "flock"),
    # git: the alias the subcommand names (shell and git forms), last pair wins.
    ("git -c alias.zz='!git push origin HEAD' zz", "git", ["git", "push"], "git alias"),
    ("git -c alias.zz=push zz origin HEAD", "git", ["git", "push"], "git alias"),
    ("git -c alias.zz=status -c alias.zz=push zz", "git", ["git", "push"], "git alias"),
    ("git -C /r -c alias.zz=push zz", "git", ["git", "-C", "/r"], "git alias"),
    # git: foreach, rebase --exec in every option form, bisect run.
    (
        "git submodule foreach 'git push origin HEAD'",
        "git",
        ["git", "push"],
        "git submodule foreach",
    ),
    (
        "git submodule --quiet foreach --recursive git push",
        "git",
        ["git", "push"],
        "git submodule foreach",
    ),
    ("git rebase -x 'git push' HEAD~1", "git", ["git", "push"], "git rebase --exec"),
    ("git rebase -x'git push' HEAD~1", "git", ["git", "push"], "git rebase --exec"),
    ("git rebase -ix 'git push' main", "git", ["git", "push"], "git rebase --exec"),
    ("git rebase --exec 'git push' HEAD~1", "git", ["git", "push"], "git rebase --exec"),
    ("git rebase --exec='git push' HEAD~1", "git", ["git", "push"], "git rebase --exec"),
    ("git rebase --exe 'git push' HEAD~1", "git", ["git", "push"], "git rebase --exec"),
    # A value-taking option's separate value is skipped, never read as the command.
    ("git rebase -X -x --exec 'git push' main", "git", ["git", "push"], "git rebase --exec"),
    (
        "git rebase --strategy-option -x --exec 'git push' main",
        "git",
        ["git", "push"],
        "git rebase --exec",
    ),
    ("git bisect run git push origin HEAD", "git", ["git", "push"], "git bisect run"),
    # a git-core binary run directly, by path or through --exec-path.
    ("/usr/lib/git-core/git-push origin HEAD", "git", ["git", "push"], "git-push"),
    ('"$(git --exec-path)/git-merge" feature', "git", ["git", "merge"], "git-merge"),
]


@pytest.mark.parametrize(("command", "exe", "head", "launcher"), OPENED)
def test_launcher_payload_is_opened(command, exe, head, launcher):
    carried = _carried(command)
    assert any(
        e == exe and argv[: len(head)] == head and by == launcher for e, argv, by in carried
    ), carried


NOT_OPENED = [
    # flock rejects -c before the lock file, and an unknown or ambiguous long option.
    "flock -c 'git push' /l",
    "flock --bogus /l git push",
    "flock --no /l git push",  # ambiguous: nonblock / no-fork
    # The alias's value lives in the environment, not the text.
    "git --config-env=alias.zz=VAR zz",
    # An alias for another subcommand does not run here.
    "git -c alias.other='!git push' status",
    # A config key that runs a shell string is not an alias (tracked on #4561).
    "git -c core.pager='git push' log",
    # find with no terminator never runs; `+` that does not follow `{}` ends nothing.
    "find . -exec git push",
    # busybox's own options carry no payload.
    "busybox --list",
]


@pytest.mark.parametrize("command", NOT_OPENED)
def test_unknowable_or_rejected_forms_stay_closed(command):
    segs, _blind = sp.analyze_checked(command)
    assert not any(s.carried_by for s in segs), [(s.exe, s.argv, s.carried_by) for s in segs]


@pytest.mark.parametrize("launcher", ["find /x -exec", "busybox", "flock /l"])
def test_payload_from_the_naive_split_fallback_is_not_opened(launcher):
    """On `_argv`'s naive-split fallback the argv keeps quotes and mis-split
    words; a payload built from it parses as an unreadable command (MEASURED:
    one real command became blind and drew three false refusals). The `find`
    row is also stopped by its missing `;` terminator; `busybox` and `flock`
    have no terminator, so only the tokenization check stops them."""
    command = f"""echo "${{d#x}}"; {launcher} sh -c 'v=$(cat "$1")' _ {{}} \\;"""
    segs, blind = sp.analyze_checked(command)
    assert blind is None, blind.cause
    assert not any(s.carried_by for s in segs)


def test_cd_inside_a_payload_does_not_reach_the_parent_scope():
    segs, _ = sp.analyze_policy("find . -exec sh -c 'cd /etc' \\; ; rm x")
    rm = [s for s in segs if s.exe == "rm"]
    assert rm and all(("chdir", "/etc") not in s.ancestors for s in rm)


def test_a_payload_that_runs_elsewhere_marks_its_directory_unknown():
    segs, _ = sp.analyze_policy("find . -execdir rm x \\;")
    (rm,) = [s for s in segs if s.exe == "rm"]
    assert ("launcher", "find") in rm.ancestors
    segs, _ = sp.analyze_policy("find . -exec rm x \\;")
    (rm,) = [s for s in segs if s.exe == "rm"]
    assert ("launcher", "find") not in rm.ancestors


def _typed(segs):
    return [(s.exe, s.argv) for s in segs if not s.carried_by]


def test_more_payloads_than_the_limit_are_dropped_alone():
    """Past the per-segment count no payload is opened, and nothing else is lost:
    the typed segments are exactly main's (PC-1; a whole-command bound here hid a
    typed `gh issue create` from the guards that ignore blind spots)."""
    over = " ".join(f"-exec echo {i} \\;" for i in range(sp.LAUNCHER_PAYLOAD_LIMIT + 1))
    command = f"find . {over}; gh issue create --title t --body b"
    segs, blind = sp.analyze_checked(command)
    assert blind is None
    assert not any(s.carried_by for s in segs)
    assert ("gh", ["gh", "issue", "create", "--title", "t", "--body", "b"]) in _typed(segs)
    at = " ".join(f"-exec echo {i} \\;" for i in range(sp.LAUNCHER_PAYLOAD_LIMIT))
    segs, blind = sp.analyze_checked(f"find . {at}")
    assert blind is None and sum(1 for s in segs if s.carried_by) == sp.LAUNCHER_PAYLOAD_LIMIT


def test_an_unreadable_payload_is_dropped_alone():
    """`sh -c "echo \\$1"` is unreadable to this parser when typed (main reports
    it blind). Inside `find -exec` it is dropped alone: the command stays
    readable and the typed `git commit` stays visible (PC-1)."""
    command = 'find . -exec sh -c "echo \\$1" _ {} \\; ; git commit -m x'
    segs, blind = sp.analyze_checked(command)
    assert blind is None
    assert not any(s.carried_by for s in segs)
    assert ("git", ["git", "commit", "-m", "x"]) in _typed(segs)
    policy, pblind = sp.analyze_policy(command)
    assert pblind is None and not any(p.scope_kind == "carried" for p in policy)


def test_alias_fan_out_stays_cheap():
    """Nested aliases used to multiply the payload per level (MEASURED 16.6 s at
    16 k characters, past the 10 s hook kill). Only the last matching alias
    opens, and payloads are charged to their own budget, so the fan-out ends
    with a handful of payloads, readable."""
    inner = " ".join(["-c alias.x=status"] * 15)
    command = "git " + " ".join([f"-c 'alias.x={inner} x'"] * 15) + " x " + " ".join(["a"] * 1500)
    segs, blind = sp.analyze_checked(command)
    assert blind is None
    assert sum(1 for s in segs if s.carried_by) <= 2


def test_nested_launchers_are_charged_to_their_own_budget():
    """Each payload is charged once to a budget of its own: one pass over the
    command (owner ruling after measuring 5.9 s at twice that). A long payload
    fits; a second launcher nested in it, re-reading nearly the whole command,
    is not opened, is kept on its launcher as dropped, and the typed segments
    stay. Short nested launchers still open (their payloads are short)."""
    tail = " ".join(["word"] * 2000)
    segs, blind = sp.analyze_checked("flock /l echo " + tail)
    assert blind is None and sum(1 for s in segs if s.carried_by) == 1
    segs, blind = sp.analyze_checked("flock /l " * 2 + "echo " + tail + "; gh issue create")
    assert blind is None
    assert sum(1 for s in segs if s.carried_by) == 1
    (inner,) = [s for s in segs if s.exe == "flock" and s.carried_by]
    assert len(inner.dropped) == 1 and inner.dropped[0].startswith("echo word")
    assert ("gh", ["gh", "issue", "create"]) in _typed(segs)
    segs, _ = sp.analyze_checked("find . -exec flock /l git push \\;")
    assert any(s.exe == "git" and s.carried_by == "flock" for s in segs)


@pytest.mark.parametrize("typed", ["gh pr create --title x --body y", "git push origin HEAD"])
def test_a_payloads_own_substitutions_cannot_starve_a_typed_one(typed):
    """The payload's whole subtree runs on its own budget, so its process
    substitutions never use up the budget a typed `<(...)` descent needs (a
    review measured the PR-open gate going BLOCK -> ALLOW through this)."""
    deep = "cat <(cat <(cat <(echo " + "A" * 140 + ")))"
    segs, blind = sp.analyze_checked(
        f"find . -maxdepth 0 -exec sh -c '{deep}' \\; ; cat <({typed})"
    )
    assert blind is None
    assert any(argv[: len(typed.split()[:2])] == typed.split()[:2] for _, argv in _typed(segs))


def test_a_dropped_payload_is_kept_on_its_launcher():
    over = " ".join(["-exec true \\;"] * sp.LAUNCHER_PAYLOAD_LIMIT) + " -exec git push \\;"
    segs, _ = sp.analyze_checked(f"find . {over}")
    (find,) = [s for s in segs if s.exe == "find"]
    assert "git push" in find.dropped
    segs, _ = sp.analyze_checked('find . -exec sh -c "echo \\$1" _ {} \\;')
    (find,) = [s for s in segs if s.exe == "find"]
    assert len(find.dropped) == 1 and find.dropped[0].startswith("sh -c ")


def test_foreach_keeps_its_later_arguments_as_data():
    """git runs `sh -c '<first> "$@"'`: only the first word is shell source.
    Joining them all as source invented a carried `rm` from a quoted argument,
    which the destructive guard then refused (review finding, real git checked)."""
    carried = _carried("git submodule foreach printf '%s\\n' 'x; rm -rf /tmp/q; git push'")
    assert [exe for exe, _, _ in carried] == ["printf"], carried
    carried = _carried("git submodule foreach 'git push' origin HEAD")
    assert ("git", ["git", "push", "origin", "HEAD"], "git submodule foreach") in carried


def test_carried_by_names_the_innermost_launcher():
    """A segment names the launcher that runs it, not the outermost one: the
    push guard's refusal quotes it, and only that launcher's grammar placed it."""
    segs, _ = sp.analyze_checked("flock /l busybox find . -exec git push x \\;")
    (git,) = [s for s in segs if s.exe == "git"]
    assert git.carried_by == "find"
    (find,) = [s for s in segs if s.exe == "find"]
    assert find.carried_by == "busybox"


def test_carried_by_reaches_the_policy_view():
    policy, _ = sp.analyze_policy("find . -execdir git status \\;")
    (git,) = [p for p in policy if p.exe == "git"]
    assert git.carried_by == "find" and git.scope_kind == "carried"


def test_ordinary_find_exec_shell_with_substitutions_stays_readable():
    """Charging a carried payload flat, without marking its nested descents as
    added work, keeps the common `find -exec sh -c '$(…)'` shape readable."""
    script = "; ".join(f'v{i}=$(grep -c x "$1")' for i in range(8))
    segs, blind = sp.analyze_checked(f"find . -name '*.py' -exec sh -c '{script}' _ {{}} \\;")
    assert blind is None, blind.cause
    assert any(s.exe == "grep" and s.carried_by == "find" for s in segs)
def test_a_plain_alias_value_is_split_the_way_git_splits_it():
    """git splits a plain alias value itself (split_cmdline, no shell): `|`, `;`
    and ` #` in it are data, and inside double quotes a backslash drops before any
    character. Spliced in as shell text, a `|rm` became a carried segment (a false
    refusal) and a `#` hid the words after it; split with shlex, `"pu\\sh"` was
    read as `pu\\sh` while git ran `push` (reviews measured each against git 2.43)."""
    carried = _carried("git -c 'alias.t=log --format=x|rm -rf /tmp/q' t")
    assert [exe for exe, _, _ in carried] == ["git"], carried
    carried = _carried('git -c "alias.pp=-C #" pp push origin HEAD')
    assert ("git", ["git", "-C", "#", "push", "origin", "HEAD"], "git alias") in carried
    carried = _carried(r"""git -c 'alias.p="pu\sh"' p origin HEAD""")
    assert ("git", ["git", "push", "origin", "HEAD"], "git alias") in carried
    carried = _carried(r"""git submodule foreach git -c 'alias.p="pu\sh"' p""")
    assert any(argv[:2] == ["git", "push"] for _, argv, _ in carried), carried


@pytest.mark.parametrize(
    ("value", "words"),
    [
        ('"a\\$b"', ["a$b"]),
        ("'a\\sb'", ["a\\sb"]),
        ('a"b c"d', ["ab cd"]),
        ("x ", ["x", ""]),
        ('"\\#"', ["#"]),
        ('"open', None),
        ("trail\\", None),
    ],
)
def test_git_split_cmdline_matches_git(value, words):
    """Rows measured against git 2.43 (`alias.zz=rev-parse --sq-quote <text>`
    prints the words git split); the real-git oracle file re-measures them."""
    assert sp._git_split_cmdline(value) == words


def test_a_find_payload_holding_an_action_word_is_opened_and_kept_unread():
    """`find -name -exec -exec CMD \\;`: find takes the first `-exec` as the
    pattern, so the parser cannot know where the payload starts. The span is still
    opened (what it may run stays visible to every guard) and is also kept on
    `dropped`, where the push gate's names-git rule decides."""
    segs, blind = sp.analyze_checked(r"find . -name -exec -exec git -c alias.p=x p \;")
    assert blind is None
    (find,) = [s for s in segs if s.exe == "find"]
    assert find.dropped == ("-exec git -c alias.p=x p",)
    carried = _carried(r"find . -exec sh -c 'rm -rf /tmp/q' -exec \;")
    assert "rm" in [exe for exe, _, _ in carried], carried
    carried = _carried(r"find . -exec grep -l x {} \;")
    assert [exe for exe, _, _ in carried] == ["grep"]


def test_a_foreach_that_resets_its_positional_words_is_also_kept_unread():
    """git runs `sh -c '<first> "$@"'`; a first word that runs `set --` changes
    what "$@" holds (MEASURED: `foreach 'set -- version; git' x` ran `git
    version`), so the quoted data may not be what runs."""
    segs, _ = sp.analyze_checked("git submodule foreach 'set -- push; git' x")
    (git,) = [s for s in segs if s.exe == "git" and not s.carried_by]
    assert git.dropped
    segs, _ = sp.analyze_checked("git submodule foreach printf '%s' x")
    (git,) = [s for s in segs if s.exe == "git" and not s.carried_by]
    assert not git.dropped
