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
