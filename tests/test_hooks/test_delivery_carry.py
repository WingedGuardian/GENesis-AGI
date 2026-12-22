"""#5029: a delivery read carries across a merge of main, and the merge arm blocks
without a settled read.

The carry is decided by the PR's OWN patch over the merge base with its base branch
(``_delivery_own_patch``), compared at the read's head and now. The compare reads are
faked through ``_TEST_GH_OWN_PATCH`` with the shapes the issue's audit measured:
a pure merge of main (carries), main changing the PR's own lines, main absorbing part
of the diff, a fix commit (all re-read), plus the limits (a file with no patch, the
300-file cap, an unreadable compare, a hook-surface PR).
"""

from __future__ import annotations

import json
import pathlib

import pytest

from tests.test_hooks import test_merge_gate_characterization as ch

# The characterization module's autouse fixtures, re-exported so they apply here.
from tests.test_hooks.test_merge_gate_characterization import (  # noqa: F401
    _hermetic_pr_files,
    _pin_canonical_public_repo,
    _reset_merge_deadline,
)

G = ch._mod
REPO = "o/r"
BASE = "c" * 40
OLD = "b" * 40
NEW = "a" * 40

PATCH_A = "@@ -1,3 +1,4 @@ def f():\n a\n+b\n c\n"
#: The same lines after a merge of main moved them down: only the hunk header differs.
PATCH_A_SHIFTED = "@@ -41,3 +41,4 @@ def f():\n a\n+b\n c\n"
#: Main changed a line inside the PR's own hunk.
PATCH_A_TOUCHED = "@@ -1,3 +1,4 @@ def f():\n a\n+b\n C\n"


def _file(name, patch, status="modified", prev=None):
    return {"filename": name, "status": status, "previous_filename": prev, "patch": patch}


def _seed(monkeypatch, before, after):
    monkeypatch.setenv(
        "_TEST_GH_OWN_PATCH",
        json.dumps({f"{BASE[:12]}..{OLD[:12]}": before, f"{BASE[:12]}..{NEW[:12]}": after}),
    )


def _carry(files=("scripts/thing.py",), base=BASE):
    return G._delivery_carry(OLD, NEW, base, REPO, list(files) if files is not None else None)


# ── the shapes the issue's audit measured ────────────────────────────────────


def test_a_pure_merge_of_main_carries(monkeypatch):
    """#4685's shape: one merge of main, the PR's own diff identical but shifted."""
    _seed(monkeypatch, [_file("a.py", PATCH_A)], [_file("a.py", PATCH_A_SHIFTED)])
    assert _carry() is None


def test_main_changing_the_prs_own_lines_rereads(monkeypatch):
    """#4828's shape: main changed lines inside the PR's hunk."""
    _seed(monkeypatch, [_file("a.py", PATCH_A)], [_file("a.py", PATCH_A_TOUCHED)])
    assert _carry() == "the PR's own change differs"


def test_main_absorbing_part_of_the_diff_rereads(monkeypatch):
    """#4581 / #4599: main landed part of the PR, so its own file set shrank."""
    _seed(monkeypatch, [_file("a.py", PATCH_A), _file("b.py", PATCH_A)], [_file("a.py", PATCH_A)])
    assert _carry() == "the PR's own change differs"


def test_a_fix_commit_rereads(monkeypatch):
    """#4979 / #5005: a fix after the read changes the PR's own patch."""
    fixed = PATCH_A.replace("+b", "+b2")
    _seed(monkeypatch, [_file("a.py", PATCH_A)], [_file("a.py", fixed)])
    assert _carry() == "the PR's own change differs"


def test_a_changed_rename_source_rereads(monkeypatch):
    """Same destination, same patch, a different file renamed into it."""
    _seed(
        monkeypatch,
        [_file("b.py", PATCH_A, "renamed", "a.py")],
        [_file("b.py", PATCH_A, "renamed", "d.py")],
    )
    assert _carry() == "the PR's own change differs"


def test_a_hunk_heading_change_alone_still_carries(monkeypatch):
    """The whole ``@@`` line is dropped, heading text included (step 1a's ``sed``)."""
    other_heading = PATCH_A.replace("def f():", "class G:")
    _seed(monkeypatch, [_file("a.py", PATCH_A)], [_file("a.py", other_heading)])
    assert _carry() is None


# ── what can never carry ─────────────────────────────────────────────────────


def test_a_hook_surface_pr_never_carries(monkeypatch):
    """Step 1a: a moved head on a hook-surface PR needs a fresh read, whatever the patch."""
    _seed(monkeypatch, [_file("a.py", PATCH_A)], [_file("a.py", PATCH_A)])
    got = _carry(files=["scripts/hooks/git_push_guard.py"])
    assert got and "enforcement-hook surface" in got


@pytest.mark.parametrize(
    "files, base, why",
    [
        (None, BASE, "changed files could not be read"),
        (("scripts/thing.py",), None, "base branch could not be read"),
    ],
)
def test_an_unreadable_input_never_carries(monkeypatch, files, base, why):
    _seed(monkeypatch, [_file("a.py", PATCH_A)], [_file("a.py", PATCH_A)])
    got = _carry(files=files, base=base)
    assert got and why in got


def test_a_file_with_neither_patch_nor_blob_never_carries(monkeypatch):
    no_patch = {"filename": "img.png", "status": "modified", "previous_filename": None}
    _seed(monkeypatch, [no_patch], [no_patch])
    assert "no comparable patch" in _carry()


EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"


def test_an_added_empty_file_carries_by_its_blob(monkeypatch):
    """MEASURED: 3 of 30 merged PRs with an older-head read added an empty
    ``__init__.py``, which GitHub lists with no ``patch``; its blob decides."""
    empty = {
        "filename": "tests/t/__init__.py",
        "status": "added",
        "previous_filename": None,
        "sha": EMPTY_BLOB,
    }
    _seed(monkeypatch, [_file("a.py", PATCH_A), empty], [_file("a.py", PATCH_A_SHIFTED), empty])
    assert _carry() is None


def test_a_binary_whose_blob_changed_rereads(monkeypatch):
    def binary(blob):
        return {"filename": "img.png", "status": "modified", "previous_filename": None, "sha": blob}

    _seed(monkeypatch, [binary("1" * 40)], [binary("2" * 40)])
    assert _carry() == "the PR's own change differs"


def test_the_300_file_cap_never_carries(monkeypatch):
    many = [_file(f"f{i}.py", PATCH_A) for i in range(300)]
    _seed(monkeypatch, many, many)
    assert "300 files" in _carry()


def test_an_unreadable_compare_never_carries(monkeypatch):
    _seed(monkeypatch, "error", [_file("a.py", PATCH_A)])
    assert "could not be read" in _carry()


def test_two_empty_own_changes_never_carry(monkeypatch):
    _seed(monkeypatch, [], [])
    assert _carry() == "both own changes read empty"


def test_the_compare_runs_against_the_prs_base_tip_and_each_read_is_bounded(monkeypatch):
    """No seam: the real ``gh`` argv names ``compare/<base tip>...<sha>`` and a timeout."""
    monkeypatch.delenv("_TEST_GH_OWN_PATCH", raising=False)
    calls = []

    class Done:
        returncode = 0
        stdout = json.dumps([_file("a.py", PATCH_A)])

    def fake_run(args, **kw):
        calls.append((args, kw.get("timeout")))
        return Done()

    monkeypatch.setattr(G.subprocess, "run", fake_run)
    assert _carry() is None
    paths = [a[2] for a, _t in calls]
    assert paths == [f"repos/{REPO}/compare/{BASE}...{OLD}", f"repos/{REPO}/compare/{BASE}...{NEW}"]
    assert all(t is not None for _a, t in calls)


# ── the merge arm ────────────────────────────────────────────────────────────


def test_the_merge_arm_blocks_without_a_settled_read(monkeypatch, capsys):
    monkeypatch.setenv("_TEST_DELIVERY_ROW", "BLOCK — no delivery check recorded")
    rc = ch._run(monkeypatch, ch._merge_cmd())
    err = capsys.readouterr().err
    assert rc == 2, err
    assert "no settled delivery read" in err
    assert "get the owner's delivery-read waiver" in err
    assert "# delivery-override" not in err  # the decision in words, never the sigil


def test_the_merge_arm_passes_a_settled_read(monkeypatch, capsys):
    monkeypatch.setenv("_TEST_DELIVERY_ROW", "ok (DELIVERS at head, basis issue:7)")
    rc = ch._run(monkeypatch, ch._merge_cmd())
    assert rc == 0, capsys.readouterr().err


def test_the_owners_waiver_passes_unread_and_is_logged(monkeypatch, capsys, tmp_path):
    log = tmp_path / "merge_overrides"
    monkeypatch.setenv("GENESIS_MERGE_OVERRIDE_DIR", str(log))
    monkeypatch.setenv("_TEST_DELIVERY_ROW", "BLOCK — no delivery check recorded")
    rc = ch._run(monkeypatch, ch._merge_cmd(trailer="# delivery-override"))
    assert rc == 0, capsys.readouterr().err
    rows = [
        json.loads(line)
        for f in sorted(log.glob("*.jsonl"))
        for line in f.read_text().splitlines()
        if line.strip()
    ]
    row = next(r for r in rows if r["sigil"] == "delivery-override")
    assert row["waived"] == "delivery-read"
    assert row["outcome"] == "allowed"


def test_the_report_and_the_merge_arm_judge_one_function(monkeypatch):
    """Both call sites name ``_check_delivery_read``, so they cannot disagree."""
    text = pathlib.Path(ch._mod.__file__).read_text(encoding="utf-8")
    report = text[text.index("def check_pr_report(") :]
    arm = text[text.index("        if merge_pr_segs:\n") :]
    assert "_check_delivery_read(" in report
    assert "_check_delivery_read(" in arm
