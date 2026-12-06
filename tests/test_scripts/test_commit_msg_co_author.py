"""Tests for the Co-authored-by refusal in scripts/hooks/commit-msg.

A ``Co-authored-by:`` trailer carries an email address, and a pushed commit
message cannot be rewritten here (no force-push). The branch leak scan reads
every commit message on a push, so one trailer leaves a branch red for good.
Contributors are credited by GitHub handle in the message text instead.
"""

import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "scripts" / "hooks" / "commit-msg"


def _run(msg: str, tmp_path: Path) -> subprocess.CompletedProcess:
    """Invoke the hook the way git does, with the fingerprint layer disabled."""
    f = tmp_path / "COMMIT_EDITMSG"
    f.write_text(msg)
    return subprocess.run(
        ["bash", str(HOOK), str(f)],
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "LC_ALL": "C.UTF-8",
            "HOME": str(tmp_path),
            "GENESIS_RELEASE_FINGERPRINTS": str(tmp_path / "absent.txt"),
        },
    )


_ADDRESS = "12345+someone@users.noreply.github.com"


@pytest.mark.parametrize(
    "trailer",
    [
        f"Co-authored-by: Someone <{_ADDRESS}>",
        f"co-authored-by: Someone <{_ADDRESS}>",
        f"CO-AUTHORED-BY:Someone <{_ADDRESS}>",
        f"Co-authored-by :\tSomeone <{_ADDRESS}>",
    ],
)
def test_a_co_author_trailer_is_refused(trailer, tmp_path):
    result = _run(f"fix: a change\n\nBody text.\n\n{trailer}\n", tmp_path)
    assert result.returncode == 1
    assert "Co-authored-by" in result.stdout
    assert "handle" in result.stdout  # the remedy names what to do instead
    assert "--no-verify" not in result.stdout  # sessions are refused that escape
    assert _ADDRESS not in result.stdout + result.stderr  # line numbers only


def test_the_trailer_is_refused_on_any_line(tmp_path):
    result = _run(f"Co-authored-by: Someone <{_ADDRESS}>\n", tmp_path)
    assert result.returncode == 1


@pytest.mark.parametrize(
    "message",
    [
        "fix: credit the contributor\n\nPorted from #5330 by its author, credited by handle.\n",
        "docs: explain why we never add a co-authored-by trailer\n",
        "fix: a change\n\n# Co-authored-by: a comment line git strips\n",
        # Indented: git never reads an indented line as a trailer.
        "fix: a change\n\nQuoted:\n    Co-authored-by: someone, in an example\n",
        # Below a `git commit -v` scissors line: the diff git strips.
        "fix: a change\n\n# ------------------------ >8 ------------------------\n"
        "diff --git a/x b/x\nCo-authored-by: a diff line\n",
    ],
)
def test_a_message_without_the_trailer_commits(message, tmp_path):
    result = _run(message, tmp_path)
    assert result.returncode == 0, result.stdout
