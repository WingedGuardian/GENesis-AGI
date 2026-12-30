"""Check Git type changes and duplicate file records in PR diffs."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).resolve().parent.parent.parent / "scripts" / "pr_shape.py"
_spec = importlib.util.spec_from_file_location("pr_shape", _MODULE_PATH)
assert _spec and _spec.loader
ps = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ps)


@pytest.fixture
def git(tmp_path):
    def run(*args, data=None):
        return subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "core.quotePath=true", *args],
            input=data,
            check=True,
            capture_output=True,
        ).stdout

    run("init", "-q")
    return run


def _tree(git, *entries):
    # Build trees directly: no OS symlink support or filesystem name restrictions.
    records = []
    for mode, path, content in entries:
        blob = git("hash-object", "-w", "--stdin", data=content).strip()
        records.append(mode.encode() + b" blob " + blob + b"\t" + path + b"\0")
    return git("mktree", "-z", data=b"".join(records)).decode().strip()


@pytest.mark.parametrize("path", ["source file.py", "source.py "])
@pytest.mark.parametrize("old_mode,new_mode", [("100644", "120000"), ("120000", "100644")])
def test_expect_accepts_a_real_git_type_change(tmp_path, git, old_mode, new_mode, path):
    def tree(mode, content):
        return _tree(git, (mode, path.encode(), content))

    old = tree(old_mode, b"old-target" if old_mode == "120000" else b"old code\n")
    new = tree(new_mode, b"new-target" if new_mode == "120000" else b"new code\n")
    diff = git("diff", "--no-color", "--no-ext-diff", "--no-textconv", old, new)
    numstat = git("diff", "--numstat", old, new).splitlines()
    assert diff.count(b"diff --git ") == 2
    assert len(numstat) == 1
    adds, deletes, _ = numstat[0].split(b"\t")
    expect = {"additions": int(adds), "deletions": int(deletes), "changedFiles": 1}
    saved = tmp_path / "type-change.diff"
    saved.write_bytes(diff)
    assert ps.main(["--diff-file", str(saved), "--expect", json.dumps(expect)]) == 0
    result = ps.count_diff(diff.decode())
    assert result["by_file"] == {path: 2}


def test_branch_diff_keeps_both_sides_without_configured_prefixes(
    git, tmp_path, monkeypatch, capsys
):
    git("config", "diff.noprefix", "true")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.org")
    old = _tree(git, ("120000", b"link", b"target"))
    new = _tree(git, ("100644", b"link", b"new line\n" * 1001))
    base = git("commit-tree", old, "-m", "link").decode().strip()
    head = git("commit-tree", new, "-p", base, "-m", "file").decode().strip()
    monkeypatch.chdir(tmp_path)
    assert ps.main(["--base", base, "--head", head]) == 0
    assert capsys.readouterr().out.strip() == "1002 override"


def test_distinct_git_names_with_the_same_display_spelling(git):
    old = _tree(git)
    new = _tree(git, ("100644", b"\xff.py", b"a\n"), ("100644", rb"\377.py", b"b\n"))
    result = ps.count_diff(git("diff", old, new).decode())
    assert not result["unparseable"]
    assert result["counted"] == 2


def test_unquoted_renames_keep_the_full_paths():
    # Both renames produce the same diff --git line, with a different split.
    diff = "".join(
        f"diff --git a/{old} b/{new}\nsimilarity index 100%\nrename from {old}\nrename to {new}\n"
        for old, new in [("first", "second b/third"), ("first b/second", "third")]
    )
    result = ps.count_diff(diff)
    assert not result["unparseable"]
    assert result["totals"]["files"] == 2


@pytest.mark.parametrize("same_type_modes", [False, True])
def test_diff_file_refuses_repeated_records(tmp_path, capsys, same_type_modes):
    if same_type_modes:
        diff = (
            "diff --git a/source.py b/source.py\n"
            "deleted file mode 100644\n"
            "--- a/source.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-one line\n"
            "diff --git a/source.py b/source.py\n"
            "new file mode 100755\n"
            "--- /dev/null\n+++ b/source.py\n@@ -0,0 +1 @@\n+other line\n"
        )
    else:
        record = (
            "diff --git a/source.py b/source.py\n"
            "--- a/source.py\n+++ b/source.py\n@@ -0,0 +1 @@\n+one line\n"
        )
        diff = record + record
    saved = tmp_path / "repeated.diff"
    saved.write_bytes(diff.encode())
    assert ps.main(["--diff-file", str(saved)]) == 2
    assert "does not parse (source.py)" in capsys.readouterr().err
