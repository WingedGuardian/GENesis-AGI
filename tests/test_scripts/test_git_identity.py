"""The default git identity a fresh install commits under (scripts/lib/git_identity.sh).

A fake `gh` on a PATH that holds nothing else stands in for the GitHub CLI, so
no real `gh` runs and nothing reaches GitHub.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

_LIB = Path(__file__).resolve().parents[2] / "scripts" / "lib" / "git_identity.sh"
_BASH = shutil.which("bash") or "/bin/bash"


def _identity(tmp_path: Path, gh_body: str | None) -> tuple[str, str]:
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True)
    # The function calls `timeout`; give the bin dir only that and the fake gh.
    timeout = shutil.which("timeout")
    assert timeout, "coreutils timeout is required"
    os.symlink(timeout, bindir / "timeout")
    if gh_body is not None:
        gh = bindir / "gh"
        gh.write_text("#!" + _BASH + "\n" + gh_body + "\n")
        gh.chmod(0o755)
    path = str(bindir)
    if gh_body is None:
        assert shutil.which("gh", path=path) is None
    proc = subprocess.run(
        [_BASH, "-c", f'. "{_LIB}"; genesis_default_git_identity'],
        env={"PATH": path, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=True,
    )
    name, email = proc.stdout.rstrip("\n").split("\t")
    return name, email


def _answer(*fields: str) -> str:
    return "printf '%s\\t%s\\t%s' " + " ".join(f"'{f}'" for f in fields)


def test_a_signed_in_account_gives_its_name_and_noreply_address(tmp_path):
    name, email = _identity(tmp_path, _answer("12345", "octocat", "Mona Lisa"))
    assert (name, email) == ("Mona Lisa", "12345+octocat@users.noreply.github.com")


def test_an_account_with_no_display_name_uses_its_login(tmp_path):
    assert _identity(tmp_path, _answer("12345", "octocat", "")) == (
        "octocat",
        "12345+octocat@users.noreply.github.com",
    )


def test_a_name_of_only_punctuation_uses_the_login(tmp_path):
    # git refuses "<>" outright ("name consists only of disallowed characters").
    for i, bad in enumerate(["<>", " . ", '".,"', "\x01"]):
        assert _identity(tmp_path / str(i), _answer("12345", "octocat", bad))[0] == "octocat"
    assert _identity(tmp_path / "ok", _answer("12345", "octocat", "<J.>"))[0] == "<J.>"


def test_the_account_is_read_from_github_com(tmp_path):
    # GH_HOST may point gh at an Enterprise server; the noreply address is GitHub.com's.
    body = 'case " $* " in *" --hostname github.com "*) ;; *) exit 1;; esac\n' + _answer(
        "12345", "octocat", "Mona"
    )
    assert _identity(tmp_path, body) == ("Mona", "12345+octocat@users.noreply.github.com")


def test_a_backslash_in_the_name_is_kept_as_written(tmp_path):
    assert _identity(tmp_path, _answer("12345", "octocat", "A\\B"))[0] == "A\\B"


def test_no_gh_falls_back_without_the_host_name(tmp_path):
    assert _identity(tmp_path, None) == ("Genesis", "genesis@localhost")


def test_a_failing_gh_falls_back(tmp_path):
    assert _identity(tmp_path, "exit 1") == ("Genesis", "genesis@localhost")


def test_an_unexpected_account_shape_falls_back(tmp_path):
    # A login or id that is not GitHub's shape never becomes an email address.
    assert _identity(tmp_path / "a", _answer("abc", "octocat", "X")) == (
        "Genesis",
        "genesis@localhost",
    )
    assert _identity(tmp_path / "b", _answer("12345", "bad login", "X"))[1] == "genesis@localhost"


_GIT = shutil.which("git")


def _ensure(tmp_path: Path, name: str | None, email: str | None) -> tuple[str, str, str]:
    """Run genesis_ensure_git_identity on a fresh repo; return (name, email, output)."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    os.symlink(shutil.which("timeout"), bindir / "timeout")
    os.symlink(_GIT, bindir / "git")
    # The fake gh records that it was asked, then answers as a signed-in account.
    (bindir / "gh").write_text(
        "#!" + _BASH + '\ntouch "$HOME/gh-called"\n' + _answer("12345", "octocat", "Mona") + "\n"
    )
    (bindir / "gh").chmod(0o755)
    env = {"PATH": str(bindir), "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run([_GIT, "init", "-q", str(repo)], env=env, check=True)
    for key, value in (("user.name", name), ("user.email", email)):
        if value is not None:
            subprocess.run([_GIT, "-C", str(repo), "config", key, value], env=env, check=True)
    out = subprocess.run(
        [_BASH, "-c", f'. "{_LIB}"; genesis_ensure_git_identity "{repo}"'],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    def read(key: str) -> str:
        return subprocess.run(
            [_GIT, "-C", str(repo), "config", key],
            env=env,
            capture_output=True,
            text=True,
        ).stdout.strip()

    return read("user.name"), read("user.email"), out


def test_ensure_fills_a_missing_email_and_keeps_the_name(tmp_path):
    name, email, out = _ensure(tmp_path, "Ada", None)
    assert (name, email) == ("Ada", "12345+octocat@users.noreply.github.com")
    assert "Git identity set to Ada <12345+octocat@users.noreply.github.com>" in out


def test_ensure_fills_a_missing_name_and_keeps_the_email(tmp_path):
    assert _ensure(tmp_path, None, "ada@example.com")[:2] == ("Mona", "ada@example.com")


def test_ensure_sets_both_when_neither_is_set(tmp_path):
    assert _ensure(tmp_path, None, None)[:2] == ("Mona", "12345+octocat@users.noreply.github.com")


def test_ensure_leaves_a_complete_identity_alone_without_asking_github(tmp_path):
    name, email, out = _ensure(tmp_path, "Ada", "ada@example.com")
    assert (name, email) == ("Ada", "ada@example.com")
    assert out == "  Git identity: Ada <ada@example.com>\n"
    assert not (tmp_path / "gh-called").exists()


def test_ensure_keeps_a_name_set_only_in_global_config(tmp_path):
    (tmp_path / ".gitconfig").write_text("[user]\n\tname = Ada\n")
    assert _ensure(tmp_path, None, None)[:2] == ("Ada", "12345+octocat@users.noreply.github.com")
