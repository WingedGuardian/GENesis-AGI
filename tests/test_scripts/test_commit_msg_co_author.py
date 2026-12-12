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


def test_a_trailer_below_a_scissors_line_is_refused(tmp_path):
    # `git commit -F` keeps everything below a scissors line; only `-v` cuts
    # there. A pasted scissors line must not hide the trailer.
    result = _run(
        "fix: a change\n\n# ------------------------ >8 ------------------------\n"
        f"Co-authored-by: Someone <{_ADDRESS}>\n",
        tmp_path,
    )
    assert result.returncode == 1
    assert _ADDRESS not in result.stdout + result.stderr


def test_a_trailer_as_the_framing_subject_is_never_echoed(tmp_path):
    # The framing advisory quotes the subject; here the subject is the trailer.
    result = _run(
        f"Co-authored-by: Someone <{_ADDRESS}> after the token was logged in plaintext\n",
        tmp_path,
    )
    assert result.returncode == 1
    assert "ADVISORY" in result.stdout  # the advisory still fires
    assert _ADDRESS not in result.stdout + result.stderr


def test_a_combined_privacy_and_trailer_block_offers_no_escape(tmp_path):
    result = _run(
        f"fix: a change\n\nSeen at 10.1.2.3.\n\nCo-authored-by: Someone <{_ADDRESS}>\n",
        tmp_path,
    )
    assert result.returncode == 1
    assert "private-range" in result.stdout  # the privacy block fired too
    assert "Co-authored-by" in result.stdout
    assert "--no-verify" not in result.stdout
    assert _ADDRESS not in result.stdout + result.stderr


def test_a_trailer_line_with_a_private_address_is_printed_by_number_only(tmp_path):
    # The private-address layer prints its matching lines; this one holds the trailer.
    result = _run(f"fix: a change\n\nCo-authored-by: Someone <{_ADDRESS}> via 10.1.2.3\n", tmp_path)
    assert result.returncode == 1
    assert "3: (a Co-authored-by line, not shown)" in result.stdout
    assert _ADDRESS not in result.stdout + result.stderr


@pytest.mark.parametrize("comment", ["#", "# ", ";", "## ", "// "])
def test_a_commented_out_trailer_is_refused(comment, tmp_path):
    # `git commit -m` and `-F` keep comment lines, address and all.
    result = _run(f"fix: a change\n\n{comment}Co-authored-by: Someone <{_ADDRESS}>\n", tmp_path)
    assert result.returncode == 1
    assert _ADDRESS not in result.stdout + result.stderr


def test_a_clean_subject_is_still_quoted_when_the_trailer_is_in_the_body(tmp_path):
    subject = "fix: the token was logged in plaintext"
    result = _run(f"{subject}\n\nCo-authored-by: Someone <{_ADDRESS}>\n", tmp_path)
    assert result.returncode == 1
    assert subject in result.stdout
    assert _ADDRESS not in result.stdout + result.stderr


def test_a_trailer_on_a_line_number_holding_a_1_does_not_withhold_the_subject(tmp_path):
    # Line 11: only line 1 itself is the subject.
    subject = "fix: the token was logged in plaintext"
    body = "".join(f"Line {n}.\n" for n in range(2, 11))
    result = _run(f"{subject}\n{body}Co-authored-by: Someone <{_ADDRESS}>\n", tmp_path)
    assert result.returncode == 1
    assert "line 11" in result.stdout
    assert subject in result.stdout


def test_a_privacy_block_alone_still_names_its_escape(tmp_path):
    result = _run("fix: a change\n\nSeen at 10.1.2.3.\n", tmp_path)
    assert result.returncode == 1
    assert "--no-verify" in result.stdout


@pytest.mark.parametrize(
    "message",
    [
        "fix: credit the contributor\n\nPorted from #5330 by its author, credited by handle.\n",
        "docs: explain why we never add a co-authored-by trailer\n",
        # Indented: git never reads an indented line as a trailer.
        "fix: a change\n\nQuoted:\n    Co-authored-by: someone, in an example\n",
        # A `git commit -v` diff below the scissors line: every diff line starts
        # with a space, `+` or `-`, so an added trailer in the diff never matches.
        "fix: a change\n\n# ------------------------ >8 ------------------------\n"
        "diff --git a/x b/x\n+Co-authored-by: a diff line\n",
    ],
)
def test_a_message_without_the_trailer_commits(message, tmp_path):
    result = _run(message, tmp_path)
    assert result.returncode == 0, result.stdout
