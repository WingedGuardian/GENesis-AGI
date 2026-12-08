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
