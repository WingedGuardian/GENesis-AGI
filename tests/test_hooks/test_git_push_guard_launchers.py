"""A push, merge or PR create run by a launcher is refused, not skipped (#2997).

On main a `git push`, `gh pr merge` or `gh pr create` carried by `find -exec`,
`busybox`, a git alias, `git submodule foreach`, `git rebase --exec`,
`git bisect run` or a `git-push` binary got NO decision: the publish gate and
the merge gate never ran. The parser now opens those payloads, and the push
guard refuses a gated operation found inside one, in the foreground and in a
dispatched session alike. Benign launcher use is untouched.

Pinned through the REAL hook as a subprocess, generated from the matrix
{launcher form} x {push, merge, create}, with a no-op arm (benign launcher
commands) and an oracle arm (the plain spellings keep their own gates).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_GUARD = Path(__file__).resolve().parents[2] / "scripts" / "hooks" / "git_push_guard.py"
_MARK = "where the push and merge gates cannot check it"

OPS = {
    "push": "git push origin HEAD",
    "merge": "gh pr merge 5 --squash --admin",
    "create": "gh pr create --fill",
}
FORMS = {
    "find-exec": "find . -maxdepth 0 -exec {c} \\;",
    "find-execdir": "find . -maxdepth 0 -execdir {c} \\;",
    "find-ok": "find . -maxdepth 0 -ok {c} \\;",
    "find-exec-plus": "find . -maxdepth 0 -exec {c} {{}} +",
    "find-exec-sh-c": "find . -maxdepth 0 -exec sh -c '{c}' \\;",
    "busybox-sh-c": "busybox sh -c '{c}'",
    "busybox-applet": "busybox env {c}",
    "toybox-sh-c": "toybox sh -c '{c}'",
    "flock-argv": "flock -s -w 7200 /tmp/x.lock {c}",
    "flock-abbrev": "flock --wai 1 /tmp/x.lock {c}",
    "flock-c": "flock /tmp/x.lock -c '{c}'",
    "foreach": "git submodule foreach '{c}'",
    "foreach-rec": "git submodule foreach --recursive '{c}'",
    "rebase-x": "git rebase -x '{c}' HEAD~1",
    "rebase-ix": "git rebase -ix '{c}' main",
    "rebase-exec-eq": "git rebase --exec='{c}' HEAD~1",
    "bisect-run": "git bisect run {c}",
    "alias-bang": "git -c alias.zz='!{c}' zz",
}
GIT_ONLY = {
    "git-core": "/usr/lib/git-core/git-push origin HEAD",
    "git-core-merge": "/usr/lib/git-core/git-merge feature",
    "alias-plain": "git -c alias.zz=push zz origin HEAD",
    "exec-path": '"$(git --exec-path)/git-push" origin HEAD',
}
BENIGN = {
    "find-exec-grep": "find . -name '*.py' -exec grep -l push {} \\;",
    "find-exec-rm": "find /tmp/xq -name '*.pyc' -exec rm {} \\;",
    "rebase-x-pytest": "git rebase -x 'pytest -q' HEAD~2",
    "foreach-status": "git submodule foreach 'git status'",
    "flock-pytest": "flock -s -w 7200 /tmp/x.lock python3 -m pytest tests/test_x.py -q",
    "busybox-ls": "busybox ls",
    "git-core-status": "/usr/lib/git-core/git-status",
    "alias-log": "git -c alias.l='log --oneline' l",
}


def _run(command: str, *, dispatched: bool, cwd: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "GENESIS_CC_SESSION"}
    if dispatched:
        env["GENESIS_CC_SESSION"] = "1"
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": str(cwd),
    }
    return subprocess.run(
        [sys.executable, str(_GUARD)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        cwd=cwd,
    )


GATED = [
    pytest.param(tmpl.format(c=c), id=f"{op}/{form}")
    for op, c in OPS.items()
    for form, tmpl in FORMS.items()
] + [pytest.param(c, id=f"push/{name}") for name, c in GIT_ONLY.items()]


@pytest.mark.parametrize("dispatched", [False, True], ids=["foreground", "dispatched"])
@pytest.mark.parametrize("command", GATED)
def test_a_gated_operation_inside_a_launcher_is_refused(command, dispatched, tmp_path):
    result = _run(command, dispatched=dispatched, cwd=tmp_path)
    assert result.returncode == 2, (result.returncode, result.stdout, result.stderr)
    assert _MARK in result.stderr, result.stderr


@pytest.mark.parametrize("command", [pytest.param(c, id=k) for k, c in BENIGN.items()])
def test_benign_launcher_use_is_not_refused_as_carried(command, tmp_path):
    result = _run(command, dispatched=False, cwd=tmp_path)
    assert _MARK not in result.stderr, result.stderr
    assert result.returncode != 2, (result.stdout, result.stderr)


#: Launchers whose payload the parser misread, dropped as over a bound, or could
#: not read: the gate never sees a carried segment, so the fail-closed half refuses
#: on the gated operation the launcher's text names (PC-1).
UNREAD = {
    "rebase-misread": "git rebase --strategy-option -x --exec 'git push origin HEAD' HEAD~1",
    "find-misread": "find . -name -exec -exec git push origin HEAD \\;",
    # A predicate's value that is an action word moves where the payload starts;
    # in an alias spelling the phrase cannot read either (a review measured exit 0).
    **{
        f"find-misread-alias{action}": f"find . -maxdepth 1 -name {action} {action} "
        "git -c alias.p=push p \\;"
        for action in ("-exec", "-ok", "-execdir")
    },
    "find-misread-later-action": "find . -name -exec -name x -exec git -c alias.p=push p \\;",
    "find-over-limit": "find . -maxdepth 0 "
    + " ".join(["-exec true \\;"] * 16)
    + " -exec gh pr merge 5 --squash --admin \\;",
    "find-unreadable": 'find . -exec sh -c "git push \\$1" _ {} \\;',
    "flock-ambiguous": "flock --no 5 /tmp/x.lock gh pr create --fill",
    "git-core-unreadable": '/usr/lib/git-core/git-push "$(cat x)"',
    # A carried help form gets no exemption (a review measured two ways the
    # exemption excused a dropped push: counted across segments, read on raw text).
    "help-alone": "find . -maxdepth 0 -exec gh pr merge --help \\;",
    "help-beside-dropped-push": "find . -maxdepth 0 -exec gh pr merge --help \\; "
    '-exec sh -c "git push \\$1" _ {} \\;',
    "help-then-dropped-push-in-next-find": "find . -maxdepth 0 -exec gh pr merge --help \\; ; "
    'find . -maxdepth 0 -exec sh -c "git push \\$1" _ {} \\;',
    "help-beside-quote-split-push": "find . -maxdepth 0 -exec gh pr merge --help \\; "
    "-exec sh -c \"gi''t push \\$1\" _ {} \\;",
    # Dropped over the count: every spelling the phrase cannot read still names git or gh.
    **{
        f"over-limit-{name}": "find . -maxdepth 0 "
        + " ".join(["-exec true \\;"] * 16)
        + f" -exec {op} \\;"
        for name, op in {
            "repo-eq": "gh --repo=o/r pr merge 1 --squash",
            "repo-R": "gh -R o/r pr merge 1 --squash",
            "C-quoted": 'git -C "/a b" push origin HEAD',
            "c-quoted": "git -c 'user.name=a b' push",
            "alias": "git -c alias.p=push p",
            "variable-verb": 'git "$v" origin',
        }.items()
    },
    "variable-verb": 'find . -maxdepth 0 -exec git "$v" origin \\;',
    # `-X` takes the next word: the real --exec is read, not `--exec` itself.
    "rebase-X-value": "git rebase -X -x --exec 'git -C\"/r\" push' main",
    # Dropped one level down (the inner launcher's payload is over the budget), in
    # a spelling the phrase cannot read and through `find`, which no older net
    # refuses: only the dropped payload kept on the inner launcher catches it.
    "nested-dropped-push": 'find . -exec busybox git -C "/a b" push '
    + " ".join(["x"] * 3000)
    + " \\;",
}
_UNREAD_MARK = "the push and merge gates could not read"
#: A launcher whose text mentions a gated WORD, never a gated operation.
PHRASE_FREE = {
    "find-grep-push": "find . -name '*.py' -exec grep -l push {} \\;",
    "commit-message": "git commit -m 'remember: git push later'",
    "rebase-interactive": "git rebase -i main",
    "foreach-merge-word": "git submodule foreach 'echo merge'",
    # Short nested launchers open whole (the payload budget has a floor).
    "find-busybox-status": "find . -exec busybox sh -c 'git status' \\;",
    "flock-busybox-log": "flock /tmp/l busybox sh -c 'git log -1'",
}


@pytest.mark.parametrize("dispatched", [False, True], ids=["foreground", "dispatched"])
@pytest.mark.parametrize("command", [pytest.param(c, id=k) for k, c in UNREAD.items()])
def test_a_launcher_whose_gated_payload_was_not_read_is_refused(command, dispatched, tmp_path):
    result = _run(command, dispatched=dispatched, cwd=tmp_path)
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert _UNREAD_MARK in result.stderr or _MARK in result.stderr, result.stderr


@pytest.mark.parametrize("command", [pytest.param(c, id=k) for k, c in PHRASE_FREE.items()])
def test_a_gated_word_without_a_gated_operation_is_not_refused(command, tmp_path):
    result = _run(command, dispatched=False, cwd=tmp_path)
    assert _UNREAD_MARK not in result.stderr and _MARK not in result.stderr, result.stderr


@pytest.mark.parametrize("command", list(OPS.values()), ids=list(OPS))
def test_a_typed_gated_operation_keeps_its_own_gate(command, tmp_path):
    """The oracle arm: the plain spelling is decided by its own gate, never by
    the carried refusal."""
    result = _run(command, dispatched=False, cwd=tmp_path)
    assert _MARK not in result.stderr, result.stderr


@pytest.mark.parametrize("dispatched", [False, True], ids=["foreground", "dispatched"])
@pytest.mark.parametrize("command", [
    pytest.param("git send-pack fixture refs/heads/fixture", id="direct"),
    "git http-push fixture refs/heads/fixture",
    "/usr/lib/git-core/git-send-pack fixture refs/heads/fixture",
    "git -C elsewhere send-pack fixture refs/heads/fixture",
    "flock fixture.lock git http-push fixture refs/heads/fixture",
    "git send-pack --help extra",
])
def test_low_level_publish_requires_git_push(command, dispatched, tmp_path):
    result = _run(command, dispatched=dispatched, cwd=tmp_path)
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert "Use `git push` so the publishing guard can check it." in result.stderr


@pytest.mark.parametrize("dispatched", [False, True], ids=["foreground", "dispatched"])
@pytest.mark.parametrize("command", [
    "git send-pack --help",
    "git -C elsewhere send-pack -h",
    "git http-push --help",
    "/usr/lib/git-core/git-send-pack --help",
    "git ls-remote",
    "git fetch-pack",
    "printf '%s' 'git send-pack'",
])
def test_help_and_read_only_git_keep_their_decision(command, dispatched, tmp_path):
    result = _run(command, dispatched=dispatched, cwd=tmp_path)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert not result.stdout, result.stdout


def test_the_gated_phrase_scan_is_linear_in_option_words():
    """An option's separate value never starts with `-`, so each word reads one
    way only, and the option run is capped. Without the first, `git -a -a … x`
    backtracked exponentially (a review measured 17 s for 36 words); without the
    second, `git -git …` re-walked the text from every `git` (26 s at 40 KB).
    Both pass the 10 s hook kill, and a killed hook permits the push typed after it."""
    import time

    sys.path.insert(0, str(_GUARD.parent))
    import git_push_guard as guard

    # Exponential (a value starting with `-`) and quadratic (an unbounded run
    # re-walked from every `git`/`gh` word) shapes, at about the hook's input cap.
    for text in ("git " + "-a " * 200 + "x", "git -git " * 5000, "gh -g " * 7000):
        started = time.perf_counter()
        assert guard._LAUNCHER_GATED_PHRASE.search(text) is None
        assert time.perf_counter() - started < 1.5, len(text)
    for text in ("git --no-pager push", "git -C /a push", "git -c a.b=c merge x"):
        assert guard._LAUNCHER_GATED_PHRASE.search(text), text


ROUND1 = {
    # git drops a backslash inside double quotes; shlex kept it (a review measured
    # the foreach form passing once the alias was split with shlex).
    "alias-backslash": r"""git -c 'alias.p="pu\sh"' p origin HEAD""",
    "foreach-alias-backslash": r"""git submodule foreach git -c 'alias.p="pu\sh"' p""",
    # find's `{}` is whatever file it matched, so no git word is there to read.
    "found-program": r"find /usr/bin -maxdepth 1 -name 'g[i]t' -exec {} push origin HEAD \;",
    "found-program-gh": r"find /usr/bin -maxdepth 1 -name 'g[h]' -exec {} pr merge 1 \;",
    # A flag between `pr` and the verb (round-2 review finding).
    "found-program-gh-flag": r"find /usr/bin -name gh -exec {} pr -R o/r create --title x --body y \;",
    "found-program-gh-flag-merge": r"find /usr/bin -name gh -exec {} pr --repo=o/r merge 1 \;",
    # Read as git, the found program carries an alias that git runs as a push
    # (round-2 premise check: a word scan of its own missed it).
    "found-program-alias": r"""find /usr/bin -name git -exec {} -c 'alias.p="pu\sh"' p origin HEAD \;""",
    "found-program-C": r"find /usr/bin -name git -exec {} -C . push origin HEAD \;",
    # The shell builds the verb; read as git it is unresolved, as typed (round 3).
    "found-program-built-verb": 'find /usr/bin -name git -exec {} "$ACTION" feature \\;',
    "found-program-built-verb-subst": "find /usr/bin -name git -exec {} $(echo pu)sh origin \\;",
    "found-program-built-gh-verb": "find /usr/bin -name gh -exec {} pr $(echo me)rge 1 \\;",
}
ROUND1_UNREAD = {
    # The first word resets what "$@" holds, so the quoted data is not what runs.
    "foreach-set-reset": "git submodule foreach 'set -- push origin HEAD; git' x",
}


@pytest.mark.parametrize("command", [pytest.param(c, id=k) for k, c in ROUND1.items()])
def test_round_one_spellings_are_refused(command, tmp_path):
    result = _run(command, dispatched=False, cwd=tmp_path)
    assert result.returncode == 2, (result.stdout, result.stderr)


@pytest.mark.parametrize("command", [pytest.param(c, id=k) for k, c in ROUND1_UNREAD.items()])
def test_a_reset_foreach_is_refused_as_unread(command, tmp_path):
    result = _run(command, dispatched=False, cwd=tmp_path)
    assert result.returncode == 2 and _UNREAD_MARK in result.stderr, result.stderr


def test_a_found_program_without_a_gated_verb_is_not_refused(tmp_path):
    result = _run(r"find . -name '*.sh' -exec {} --version \;", dispatched=False, cwd=tmp_path)
    assert result.returncode != 2, result.stderr
