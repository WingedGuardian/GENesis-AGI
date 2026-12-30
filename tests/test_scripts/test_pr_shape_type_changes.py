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


@pytest.mark.parametrize("old_mode,new_mode", [("100644", "120000"), ("120000", "100644")])
def test_expect_accepts_a_real_git_type_change(tmp_path, old_mode, new_mode):
    def git(*args, data=None):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args], input=data, check=True, capture_output=True
        ).stdout

    def tree(mode, content):
        # Set the mode in the index directly so the test needs no OS symlink support.
        blob = git("hash-object", "-w", "--stdin", data=content).decode().strip()
        git("update-index", "--add", "--cacheinfo", f"{mode},{blob},source file.py")
        return git("write-tree").decode().strip()

    git("init", "-q")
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
    assert result["by_file"] == {"source file.py": 2}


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
