"""The launcher grammar the parser models, checked against the REAL programs.

`_launcher_payloads` claims "this launcher runs THAT command" for each form it
opens. A claim about another program's grammar is an experiment, not a
judgement, so each form here is run for real with a harmless payload that
prints a marker. Two facts must hold together: the program printed the marker
(it really ran the payload), and the parser opened a carried segment for
exactly that payload. The forms the parser refuses to open are run too, and
must not run the payload (the program rejects them).

Skipped where a program is not installed; GitHub's runners have find, flock and
git, so CI measures every row except busybox and toybox.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"
sys.path.insert(0, str(_HOOKS))

import shell_parse as sp  # noqa: E402

MARK = "ORACLE-MARK-2997"
PAYLOAD = f"printf {MARK}"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Two commits, so `rebase` and `bisect` have something to walk."""
    if not shutil.which("git"):
        pytest.skip("git not installed")
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    for n in (1, 2):
        (r / f"f{n}").write_text(str(n))
        _git(r, "add", ".")
        _git(r, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", f"c{n}")
    return r


def _env(home: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        HOME=str(home),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.com",
        GIT_EDITOR="true",
    )
    return env


def _real(command: str, cwd: Path) -> str:
    p = subprocess.run(
        ["bash", "-c", command], cwd=cwd, capture_output=True, text=True, timeout=60, env=_env(cwd)
    )
    return p.stdout + p.stderr


def _parser_opens_payload(command: str) -> bool:
    segs, blind = sp.analyze_checked(command)
    assert blind is None, blind.cause
    return any(s.carried_by and s.argv[:2] == ["printf", MARK] for s in segs)


FORMS = [
    ("find", f"find . -maxdepth 0 -exec {PAYLOAD} \\;"),
    ("find", f"find . -maxdepth 0 -execdir {PAYLOAD} \\;"),
    ("find", f"find . -maxdepth 0 -exec {PAYLOAD} {{}} +"),
    ("flock", f"flock -s -w 5 ./l {PAYLOAD}"),
    ("flock", f"flock -sw5 ./l {PAYLOAD}"),
    ("flock", f"flock --wai 5 ./l {PAYLOAD}"),
    ("flock", f"flock --timeout=5 ./l {PAYLOAD}"),
    ("flock", f"flock ./l -c '{PAYLOAD}'"),
    ("flock", f"flock ./l --command '{PAYLOAD}'"),
    ("git", f"git -c alias.zz='!{PAYLOAD}' zz"),
    ("git", f"git -c alias.zz='!true' -c alias.zz='!{PAYLOAD}' zz"),
    ("git", f"git rebase -x '{PAYLOAD}' HEAD~1"),
    ("git", f"git rebase -x'{PAYLOAD}' HEAD~1"),
    ("git", f"git rebase --exec='{PAYLOAD}' HEAD~1"),
    ("git", f"git rebase --exe '{PAYLOAD}' HEAD~1"),
    # An interactive bundle carrying x; GIT_EDITOR=true accepts the todo list.
    ("git", f"git rebase -ix '{PAYLOAD}' HEAD~1"),
    ("git", f"git bisect start HEAD HEAD~1 >/dev/null && git bisect run {PAYLOAD}"),
    ("busybox", f"busybox {PAYLOAD}"),
    ("toybox", f"toybox {PAYLOAD}"),
]


@pytest.mark.parametrize(("program", "command"), FORMS, ids=[c for _, c in FORMS])
def test_the_program_runs_the_payload_the_parser_opens(program, command, repo):
    if not shutil.which(program):
        pytest.skip(f"{program} not installed")
    assert MARK in _real(command, repo), "the real program did not run this payload"
    assert _parser_opens_payload(command), "the parser did not open the payload it runs"


def test_git_core_binary_runs_and_is_opened(repo):
    """`$(git --exec-path)/git-<verb>` runs that verb; the parser reads it as `git <verb>`."""
    out = _real('"$(git --exec-path)/git-rev-parse" --verify HEAD', repo)
    assert len(out.strip()) == 40, out
    segs, _ = sp.analyze_checked('"$(git --exec-path)/git-rev-parse" --verify HEAD')
    assert any(s.carried_by and s.argv[:2] == ["git", "rev-parse"] for s in segs)


@pytest.mark.parametrize(
    "command",
    [f"git submodule foreach '{PAYLOAD}'", f"git submodule --quiet foreach --recursive {PAYLOAD}"],
)
def test_submodule_foreach_runs_the_payload_the_parser_opens(command, repo):
    sub = repo.parent / "sub"
    sub.mkdir()
    _git(sub, "init", "-q", "-b", "main")
    (sub / "s").write_text("s")
    _git(sub, "add", ".")
    _git(sub, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "s")
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sub"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=_env(repo),
    )
    assert MARK in _real(command, repo), "git did not run the foreach payload"
    assert _parser_opens_payload(command)


REJECTED = [
    # flock rejects -c before the lock file, and an ambiguous long prefix.
    ("flock", f"flock -c '{PAYLOAD}' ./l"),
    ("flock", f"flock --no ./l {PAYLOAD}"),
    # find refuses an action with no terminator.
    ("find", f"find . -maxdepth 0 -exec {PAYLOAD}"),
]


@pytest.mark.parametrize(("program", "command"), REJECTED, ids=[c for _, c in REJECTED])
def test_a_form_the_program_rejects_is_not_opened(program, command, repo):
    if not shutil.which(program):
        pytest.skip(f"{program} not installed")
    assert MARK not in _real(command, repo), "the real program ran a form assumed rejected"
    segs, _ = sp.analyze_checked(command)
    assert not any(s.carried_by for s in segs)


@pytest.mark.parametrize(
    "text",
    ['a b', '"pu\\sh"', '"a\\$b"', "'a\\sb'", 'a\\ b', 'a"b c"d', '"x\\"y"', "x ",
     '"\\#"', "a#b", "''", '"open', "trail\\"],
)
def test_the_alias_splitter_matches_real_git(text, repo):
    """`alias.zz=rev-parse --sq-quote <text>` makes git print, quoted, exactly the
    words its own split_cmdline made of <text>; the parser's port must agree,
    including refusing what git refuses."""
    import shlex

    p = subprocess.run(
        ["git", "-c", f"alias.zz=rev-parse --sq-quote {text}", "zz"],
        cwd=repo, capture_output=True, text=True, timeout=60, env=_env(repo),
    )
    mine = sp._git_split_cmdline(f"rev-parse --sq-quote {text}")
    if p.returncode != 0:
        assert mine is None, (text, p.stderr)
    else:
        assert mine is not None and mine[2:] == shlex.split(p.stdout), (text, p.stdout)
