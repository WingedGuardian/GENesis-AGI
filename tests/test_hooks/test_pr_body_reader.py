"""Which earlier ``git push`` leaves a create's ``--body-file`` readable (#5215).

The push guard requires a first push to open its PR in the same command,
``git push -u origin HEAD && gh pr create ... --body-file <file>``. The body reader
used to treat any earlier step that is not on its closed list of programs that
cannot write a file as a possible writer, so that required shape left the body
unknown, and the PR-open gate refuses a spec-built create whose body it cannot
read. ``_trusted_push`` accepts exactly the push guard's shape and nothing wider:
an option that runs a program (``--receive-pack``, ``--exec``), a remote word git
would read as a path, or any other position or join stays a possible writer.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"
sys.path.insert(0, str(_HOOKS))

import pr_body_reader  # noqa: E402
from shell_parse import analyze_checked, gh_option_values  # noqa: E402

CREATE = 'gh pr create --title "t" --body-file b.md'
BODY = "What.\n\nSpec: x-design.md\n"
_BODY_OPTS = frozenset({"-F", "--body-file", "-b", "--body"})


def _read(cmd: str, cwd: Path) -> str | None:
    """The body the reader returns for the command's last ``gh`` create, as the
    PR-open gate and the issue gate call it."""
    segs, blind = analyze_checked(cmd)
    assert blind is None, cmd
    k = max(i for i, s in enumerate(segs) if s.exe == "gh")
    seg = segs[k]
    opts = gh_option_values(list(seg.argv), _BODY_OPTS)
    known = pr_body_reader.cwd_known(segs, k, str(cwd))
    found = pr_body_reader.body(opts, k, seg, segs, cmd, known, str(cwd), None)
    return None if found is None else found[0]


@pytest.fixture
def cwd(tmp_path):
    (tmp_path / "b.md").write_text(BODY)
    return tmp_path


TRUSTED = [
    "git push",
    "git push -q",
    "git push --quiet",
    "git push -v",
    "git push --verbose",
    "git push --no-verify",
    "git push -u origin HEAD",
    "git push --set-upstream origin HEAD",
    "git push origin HEAD:refs/heads/x",
    "git push -u origin",
    "git push --quiet --verbose origin br",
]


@pytest.mark.parametrize("push", TRUSTED)
def test_the_push_guard_shape_leaves_the_body_readable(cwd, push):
    assert _read(f"{push} && {CREATE}", cwd) == BODY


UNTRUSTED = [
    # options that take a value, run a program, force, or are not on the list
    "git push -o x",
    "git push --push-option=x",
    "git push --force",
    "git push --force-with-lease",
    "git push origin +HEAD",
    "git push --repo=x",
    "git push --receive-pack=x",
    "git push --exec=x",
    "git push --",
    "git push --set-up",
    "git push -uq",
    # a global option before `push`, a prefix, a wrapper, a path-qualified git
    "git -c k=v push",
    "git -C dir push",
    "git --git-dir=x push",
    "X=1 git push",
    "command git push",
    "/usr/bin/git push",
    # remote words other than `origin`: git reads a non-remote word as a path
    "git push r",
    "git push upstream",
    "git push ./r",
    "git push /abs/r",
    "git push .",
    "git push ..",
    "git push https://x/y.git",
    "git push ext::x",
    "git push HEAD",
    # positionals: three, a refspec outside the pattern, a delete refspec
    "git push origin HEAD extra",
    "git push origin HEAD^",
    "git push origin br~1",
    "git push origin :br",
    # a carriage return: shlex splits on it and bash does not, so bash pushes to
    # the local path `origin<CR>./r` and runs that repository's hooks
    "git push origin\r./r",
    "git push -u\rorigin HEAD",
    # not top level, or negated
    "! git push",
    "( git push )",
    "{ git push; }",
]


@pytest.mark.parametrize("push", UNTRUSTED)
def test_any_other_push_is_a_possible_writer(cwd, push):
    assert _read(f"{push} && {CREATE}", cwd) is None


def test_a_refspec_with_a_variable_is_a_possible_writer(cwd):
    assert _read('git push origin "HEAD:$X" && ' + CREATE, cwd) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "git push ; " + CREATE,
        "git push || " + CREATE,
        "git push & " + CREATE,
        "git push && true && " + CREATE,
        "git push -u origin HEAD\n&& " + CREATE,
        "cd x && git push && " + CREATE,
        "true && git push -u origin HEAD && " + CREATE,
        "git push -u origin HEAD#x && " + CREATE,
    ],
)
def test_the_push_must_be_the_only_step_joined_by_and(cwd, cmd):
    """Exactly two steps, the push first and `&&` into the create, as the push
    guard requires: any other position or join stays untrusted."""
    assert _read(cmd, cwd) is None


@pytest.mark.parametrize(
    "tail", [" & cp bad.md b.md", " | cp bad.md b.md", " |& cp bad.md b.md", " && echo done"]
)
def test_a_step_after_the_create_leaves_the_push_untrusted(cwd, tail):
    """Exactly two steps, as the push guard's shape: a step after the create can run
    while gh reads the file (`&` backgrounds the pair, `|` runs beside gh)."""
    assert _read(f"git push -u origin HEAD && {CREATE}{tail}", cwd) is None


def test_the_whole_command_rules_still_apply_after_a_trusted_push(cwd):
    """A redirect or `tee` anywhere in the command still makes the file unknown."""
    assert _read(f"git push -u origin HEAD 2>log && {CREATE}", cwd) is None
    assert _read(f"git push -u origin HEAD && {CREATE} | tee out", cwd) is None


def test_the_push_text_rule_is_the_push_guards_own():
    """The reader trusts no push text the push guard's first-push shape refuses:
    its forbidden characters are the guard's, plus `#`."""
    import git_push_guard  # noqa: PLC0415 - heavy; only this test needs it

    assert pr_body_reader._PUSH_TEXT_FORBIDDEN - {"#"} == git_push_guard._SINGLE_PUSH_FORBIDDEN


def test_the_create_alone_and_the_inert_steps_are_unchanged(cwd):
    assert _read(CREATE, cwd) == BODY
    assert _read(f"echo hi && {CREATE}", cwd) == BODY
    assert _read(f"cat x && {CREATE}", cwd) is None
