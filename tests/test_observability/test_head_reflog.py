"""genesis.observability.head_reflog: the one seam onto serving_commit.py's reader.

The graph census and the alias-text repair both ask "which commits has HEAD
held since T" under the deploy scripts' trust rules. They read it through this
module's public names; a reader that cannot load, a reflog that cannot be read
or an unreadable expiry setting is "unknown" (``read`` returns None), and the
reader's own refusals arrive as ``ReflogUnknown``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from genesis.observability import head_reflog


def _line(old: str, new: str, ts: int) -> str:
    return f"{old} {new} T <t@example.invalid> {ts} +0000\tcheckout: moving\n"


def _repo(root: Path) -> tuple[Path, str]:
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    root.mkdir(parents=True)
    (root / "README").write_text("x\n")
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    subprocess.run([*git, "config", "gc.reflogExpireUnreachable", "never"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "x"], check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
    return root, head.stdout.strip()


def test_read_returns_the_reflog_with_the_trust_rules_of_the_deploy_reader(tmp_path):
    repo, head = _repo(tmp_path / "r")
    log = head_reflog.read(repo)
    assert log is not None
    assert log.expiry == 0  # "never" expires
    assert log.moves()[-1][1] == head
    assert log.held_since(log.moves()[-1][2] + 5, head) == [head]


def test_the_readers_refusal_is_the_public_exception():
    a, b, c, d = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
    reader = head_reflog.load_reader()
    log = head_reflog.HeadReflog(_line(a, b, 100) + _line(c, d, 200), 0, reader)
    with pytest.raises(head_reflog.ReflogUnknown, match="gap"):
        log.held_since(150, d)
    with pytest.raises(head_reflog.ReflogUnknown, match="shape"):
        head_reflog.HeadReflog("not a reflog line\n", 0, reader).moves()


def test_an_unloadable_reader_or_unreadable_reflog_is_unknown(tmp_path, monkeypatch):
    repo, _ = _repo(tmp_path / "r")
    assert head_reflog.read(tmp_path / "not-a-repo") is None
    monkeypatch.setattr(head_reflog, "_reader_path", lambda: tmp_path / "missing.py")
    assert head_reflog.load_reader() is None
    assert head_reflog.read(repo) is None


def test_an_unset_expiry_is_gits_thirty_day_default(tmp_path):
    repo, _ = _repo(tmp_path / "r")
    subprocess.run(
        ["git", "-C", str(repo), "config", "--unset", "gc.reflogExpireUnreachable"], check=True
    )
    import time

    cutoff = head_reflog.expiry_cutoff(repo)
    assert cutoff is not None and abs(cutoff - (time.time() - 30 * 86400)) < 60
