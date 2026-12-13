"""Tests for scripts/worktree_lifecycle.py — the daily worktree reaper.

Regression coverage for the detached-HEAD blind spot: ``git worktree list
--porcelain`` emits a bare ``detached`` line (no ``branch``) for a detached
worktree, so the reaper used to default ``branch="unknown"`` and skip such
worktrees forever even when their HEAD commit is fully merged into ``main``.

These use REAL git repos in ``tmp_path`` (the house pattern from
``test_git_repair.py``); the reaper shells out to git directly, so there is no
mock seam. The load-bearing invariants under test:
  * ``_list_worktrees`` marks a detached worktree (``detached=True``, no ``branch``);
  * a detached HEAD at a MERGED commit is classified reapable, at an UNMERGED
    commit is kept (fail-safe);
  * the branch path is unchanged (merged branch still reaped);
  * ``main()`` reaps ONLY the merged worktrees and trashes recoverably;
  * a trashed detached worktree round-trips through ``_recover`` (re-added detached
    at its commit), not just a plain-directory move.
"""

from __future__ import annotations

import contextlib
import errno
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "worktree_lifecycle.py"
_spec = importlib.util.spec_from_file_location("worktree_lifecycle", _SCRIPT)
wl = importlib.util.module_from_spec(_spec)
sys.modules["worktree_lifecycle"] = wl
_spec.loader.exec_module(wl)


# ─── fixtures / helpers ──────────────────────────────────────────────────────


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _age_path(path: Path, days: float) -> None:
    """Backdate every entry in a worktree past the stale gate.

    RECURSIVE, and `follow_symlinks=False`. Both matter, and the second was a
    silent hole: `os.utime` FOLLOWS a symlink by default, so a link with an
    absolute or dangling target raised OSError, got swallowed by the suppress,
    and kept its original mtime while this helper reported success. The worktree
    then read as ACTIVE through a channel the old depth-limited activity walk
    never sampled, so nothing noticed until `_last_activity_time` started
    consulting git for edits at any depth.

    The docstring also used to say "dir + top-2 levels" and mirror the walk's
    sampling. That description was already wrong -- the loop below is `rglob` --
    and pinning a test helper to the shape of the thing under test is how a
    fixture stops being able to express the case that breaks it.
    """
    old = time.time() - days * 86400
    os.utime(path, (old, old))
    for item in path.rglob("*"):
        if ".git" in item.parts:
            continue
        with contextlib.suppress(OSError, NotImplementedError):
            os.utime(item, (old, old), follow_symlinks=False)
    if (path / ".git").exists():
        _age_reflog(path, days)


def _age_reflog(repo_path: Path, days: float) -> None:
    """Backdate the timestamp IN every HEAD reflog entry. The activity clock
    reads when HEAD last moved from the entries themselves, not the file's mtime
    (which `git gc` rewrites), so a fixture that committed and then aged its
    files would otherwise still read as committed just now."""
    git_dir = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--absolute-git-dir"],
        check=True, capture_output=True,
    ).stdout.strip()  # bytes: a fixture path may not be UTF-8
    log = Path(os.fsdecode(git_dir)) / "logs" / "HEAD"
    if not log.exists():
        return
    stamp = str(int(time.time() - days * 86400)).encode()
    lines = []
    for line in log.read_bytes().split(b"\n"):
        head, tab, msg = line.partition(b"\t")
        fields = head.split(b" ")
        if len(fields) >= 4:
            fields[-2] = stamp
            line = b" ".join(fields) + tab + msg
        lines.append(line)
    log.write_bytes(b"\n".join(lines))


def _age_git_dir(repo_path: Path, days: float) -> None:
    """Backdate a repository's git directory, wherever it lives. `_age_path`
    skips `.git`, and a submodule's git dir is outside the worktree entirely."""
    git_dir = Path(_git(repo_path, "rev-parse", "--absolute-git-dir").strip())
    old = time.time() - days * 86400
    for p in [git_dir, *git_dir.rglob("*")]:
        with contextlib.suppress(OSError):
            os.utime(p, (old, old), follow_symlinks=False)


def _add_submodule_worktree(repo: Path, tmp_path: Path, name: str) -> Path:
    """A worktree of ``repo`` holding an initialised submodule ``mod`` whose
    only file is ``mod/a/b/s.txt``, with two commits so a checkout can move it.
    Nothing is aged."""
    sub = tmp_path / f"{name}-src"
    sub.mkdir()
    _git(sub, "init", "-q", "-b", "main")
    _git(sub, "config", "user.email", "t@t")
    _git(sub, "config", "user.name", "t")
    (sub / "a" / "b").mkdir(parents=True)
    (sub / "a" / "b" / "s.txt").write_text("v1\n")
    _git(sub, "add", "-A")
    _git(sub, "commit", "-qm", "v1")
    (sub / "a" / "b" / "s.txt").write_text("v2\n")
    _git(sub, "commit", "-qam", "v2")
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "mod")
    _git(repo, "commit", "-qm", f"add submodule for {name}")
    wt = tmp_path / name
    _git(repo, "worktree", "add", "-q", "-b", f"{name}-br", str(wt), "main")
    _git(wt, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q")
    return wt


def _age_submodule_worktree(wt: Path, days: float) -> None:
    _age_path(wt, days)
    old = time.time() - days * 86400
    os.utime(wt / "mod" / ".git", (old, old))
    _age_git_dir(wt / "mod", days)


# Every module path the reaper WRITES to. Each is redirected below; the guard
# test at the bottom fails if a new one is added without being listed here.
_WRITABLE_PATH_CONSTANTS = ("TRASH_DIR", "LOG_DIR", "TOMBSTONE_INDEX", "BOARD_CACHE")


@pytest.fixture(autouse=True)
def _isolate_write_targets(tmp_path, monkeypatch):
    """Never let a test write into the operator's real ~/.genesis.

    Autouse and module-wide on purpose. This leak has happened TWICE — first the
    tombstone index, then the board cache — and both times it was silent: a write
    to a file nobody was watching, from tests that call helpers directly rather
    than going through ``_run_main``. Redirecting by NAME here, plus the guard
    test below, is what makes a third instance impossible rather than unlikely.
    """
    for name in _WRITABLE_PATH_CONSTANTS:
        monkeypatch.setattr(wl, name, tmp_path / f"isolated-{name.lower()}")


@pytest.fixture
def reaper_repo(tmp_path: Path):
    """A real repo with detached + branch worktrees in known merge states.

    Returns an object with: ``repo`` (main tree), the commit shas ``c0``/``c1``
    (both on main) and ``c_side`` (NOT on main), and the worktree paths.
    """
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.email", "s@s")
    _git(repo, "config", "user.name", "s")

    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "c0")
    c0 = _git(repo, "rev-parse", "HEAD").strip()

    (repo / "b.txt").write_text("b\n")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-q", "-m", "c1")
    c1 = _git(repo, "rev-parse", "HEAD").strip()  # main tip; c0 is an ancestor

    # A commit that will NOT be in main's history (reachable only via a worktree).
    _git(repo, "branch", "sidebr", c1)
    _git(repo, "worktree", "add", "-q", str(tmp_path / "_sidewt"), "sidebr")
    (tmp_path / "_sidewt" / "s.txt").write_text("s\n")
    _git(tmp_path / "_sidewt", "add", "s.txt")
    _git(tmp_path / "_sidewt", "commit", "-q", "-m", "c-side")
    c_side = _git(tmp_path / "_sidewt", "rev-parse", "HEAD").strip()
    _git(repo, "worktree", "remove", "--force", str(tmp_path / "_sidewt"))
    _git(repo, "branch", "-D", "sidebr")  # c_side now only reachable via a detached HEAD

    # A real branch that is merged into main (points at the ancestor c0).
    _git(repo, "branch", "merged-br", c0)

    wt_det_merged = tmp_path / "wt_det_merged"
    wt_det_unmerged = tmp_path / "wt_det_unmerged"
    wt_branch_merged = tmp_path / "wt_branch_merged"
    _git(repo, "worktree", "add", "-q", "--detach", str(wt_det_merged), c0)
    _git(repo, "worktree", "add", "-q", "--detach", str(wt_det_unmerged), c_side)
    _git(repo, "worktree", "add", "-q", str(wt_branch_merged), "merged-br")

    # Push all three past the 14-day inactivity gate.
    for p in (wt_det_merged, wt_det_unmerged, wt_branch_merged):
        _age_path(p, 20)

    return type(
        "ReaperRepo",
        (),
        {
            "repo": repo,
            "c0": c0,
            "c1": c1,
            "c_side": c_side,
            "wt_det_merged": wt_det_merged,
            "wt_det_unmerged": wt_det_unmerged,
            "wt_branch_merged": wt_branch_merged,
        },
    )()


def _wt_by_path(repo: Path, target: Path) -> dict:
    for wt in wl._list_worktrees(repo):
        if Path(wt["path"]) == target:
            return wt
    raise AssertionError(f"worktree not found: {target}")


# ─── _list_worktrees: detached marking ───────────────────────────────────────


def test_list_worktrees_marks_detached(reaper_repo):
    wt = _wt_by_path(reaper_repo.repo, reaper_repo.wt_det_merged)
    assert wt.get("detached") is True
    assert "branch" not in wt
    assert wt["head"] == reaper_repo.c0


def test_list_worktrees_branch_worktree_unmarked(reaper_repo):
    wt = _wt_by_path(reaper_repo.repo, reaper_repo.wt_branch_merged)
    assert wt.get("detached") is not True
    assert wt["branch"] == "merged-br"


# ─── _is_merged: detached evaluated by HEAD commit ───────────────────────────


def test_is_merged_detached_at_merged_commit(reaper_repo):
    wt = _wt_by_path(reaper_repo.repo, reaper_repo.wt_det_merged)
    assert wl._is_merged(wt["head"], reaper_repo.repo, is_branch=False) is True


def test_is_merged_detached_at_unmerged_commit(reaper_repo):
    wt = _wt_by_path(reaper_repo.repo, reaper_repo.wt_det_unmerged)
    assert wl._is_merged(wt["head"], reaper_repo.repo, is_branch=False) is False


def test_is_merged_branch_still_works(reaper_repo):
    # Regression guard: the branch path (Method 1 short-circuits, no gh) is unchanged.
    assert wl._is_merged("merged-br", reaper_repo.repo, is_branch=True) is True


# ─── main(): end-to-end wiring — reap only the merged, trash recoverably ──────


def _run_main(monkeypatch, repo: Path, trash: Path, *, argv=("worktree_lifecycle.py",)):
    monkeypatch.setattr(wl, "_repo_root", lambda: repo)
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    # TOMBSTONE_INDEX defaults to a path under the real ~/.genesis. Without this
    # redirect every reaper test appends rows describing tmp_path worktrees to the
    # operator's live index — measured, 20 junk rows from one run.
    monkeypatch.setattr(wl, "TOMBSTONE_INDEX", trash / "tombstones.jsonl")
    monkeypatch.setattr(sys, "argv", list(argv))
    return wl.main()


def _tombstones(trash: Path) -> list[dict]:
    """Rows the run appended to the (redirected) tombstone index."""

    f = trash / "tombstones.jsonl"
    if not f.exists():
        return []
    return [json.loads(line) for line in f.read_text().splitlines() if line.strip()]


def test_main_archives_both_lanes_and_deletes_nothing(reaper_repo, tmp_path, monkeypatch):
    """Every reaped worktree becomes a recoverable archive. NOTHING is deleted.

    All three fixtures are 20 days idle, so merged and unmerged alike are past
    their thresholds. The point of this test is that the two lanes differ only in
    the LABEL they carry, never in whether the work survives: a merged worktree
    is a duplicate of main and an unmerged one may be the only copy, but the
    reaper is not the thing that decides either is expendable.
    """
    trash = tmp_path / "trash"
    rc = _run_main(monkeypatch, reaper_repo.repo, trash)
    assert rc == 0

    # All three left their working paths...
    for wt in (reaper_repo.wt_det_merged,
               reaper_repo.wt_branch_merged,
               reaper_repo.wt_det_unmerged):
        assert not wt.exists(), f"{wt.name} should have been reaped"

    # ...and all three are recoverable archives, not holes.
    archives = sorted(a.name for a in trash.glob("*.tar.gz"))
    assert len(archives) == 3, f"expected 3 archives, got {archives}"
    for stem in ("wt_det_merged", "wt_branch_merged", "wt_det_unmerged"):
        assert any(a.startswith(stem) for a in archives), f"{stem} missing from {archives}"

    # The branch of a MERGED worktree is left alone. An earlier revision deleted
    # it; a branch ref is the cheapest handle onto the commits a session made.
    assert _git(reaper_repo.repo, "branch", "--list", "merged-br").strip() != ""


def test_lane_is_recorded_but_changes_no_outcome(reaper_repo, tmp_path, monkeypatch):
    """Lane survives as provenance on the metadata, distinguishing the two cases."""

    trash = tmp_path / "trash"
    _run_main(monkeypatch, reaper_repo.repo, trash)

    metas = [json.loads(f.read_text()) for f in trash.glob("*.meta.json")]
    assert metas, f"no sidecar metadata written: {list(trash.iterdir())}"
    got = {m["original_path"].rsplit("/", 1)[-1]: m["lane"] for m in metas}
    assert got["wt_det_unmerged"] == "unmerged"
    assert got["wt_det_merged"] == "merged"
    assert got["wt_branch_merged"] == "merged"


def test_tombstone_index_records_every_reap(reaper_repo, tmp_path, monkeypatch):
    """The index is what makes the trash greppable without unpacking archives.

    It must carry the facts that die with the worktree: which branch, which
    commit, which lane, and the commits that exist nowhere but here.
    """
    trash = tmp_path / "trash"
    _run_main(monkeypatch, reaper_repo.repo, trash)

    rows = _tombstones(trash)
    assert len(rows) == 3, f"expected one tombstone per reap, got {len(rows)}"

    by_name = {r["original_path"].rsplit("/", 1)[-1]: r for r in rows}
    unmerged = by_name["wt_det_unmerged"]
    assert unmerged["lane"] == "unmerged"
    assert unmerged["commit"] == reaper_repo.c_side
    assert unmerged["archive"].endswith(".tar.gz")
    # The unmerged detached commit is not in main, so it is exactly the work a
    # tombstone exists to name.
    assert any(reaper_repo.c_side[:7] in c for c in unmerged["unique_commits"]), \
        f"unique commits should name c_side, got {unmerged['unique_commits']}"

    merged = by_name["wt_branch_merged"]
    assert merged["lane"] == "merged"
    assert merged["unique_commits"] == []


def test_archive_is_verified_before_the_directory_goes(reaper_repo, tmp_path, monkeypatch):
    """A failed compression keeps the uncompressed directory rather than losing it.

    This is the invariant that makes compression safe to add at all: it is an
    optimisation, and it must never be the reason a recovery is impossible.
    """
    trash = tmp_path / "trash"

    def _boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(wl.tarfile, "open", _boom)
    _run_main(monkeypatch, reaper_repo.repo, trash)

    assert not list(trash.glob("*.tar.gz")), "no archive should survive a failed write"
    dirs = [d for d in trash.iterdir() if d.is_dir() and d.name != "logs"]
    assert len(dirs) == 3, f"all three must remain as directories, got {dirs}"
    for d in dirs:
        assert (d / ".trash_meta.json").exists()


# ─── _recover: detached round-trip (Part 3) ──────────────────────────────────


def test_recover_detached_roundtrip(reaper_repo, tmp_path, monkeypatch):
    """Detached round-trip, now exercised on the UNMERGED worktree.

    Retargeted deliberately: the merged detached worktree no longer reaches the
    trash at all (it is deleted outright), so the unmerged one is the only
    detached entry a recovery can be tested against — and it is also the case
    that actually matters, since its commit is reachable from nowhere else.
    """
    trash = tmp_path / "trash"
    _run_main(monkeypatch, reaper_repo.repo, trash)
    assert not reaper_repo.wt_det_unmerged.exists()

    # Recover it — must come back as a DETACHED worktree at the original commit,
    # not a plain-directory move.
    ok = wl._recover("wt_det_unmerged", reaper_repo.repo)
    assert ok is True
    assert reaper_repo.wt_det_unmerged.exists()

    head = _git(reaper_repo.wt_det_unmerged, "rev-parse", "HEAD").strip()
    assert head == reaper_repo.c_side
    # Detached HEAD: symbolic-ref for HEAD fails (not on a branch).
    detached = subprocess.run(
        ["git", "-C", str(reaper_repo.wt_det_unmerged), "symbolic-ref", "-q", "HEAD"],
        capture_output=True,
    )
    assert detached.returncode != 0, "recovered worktree should be detached, not on a branch"


def test_recover_legacy_branch_entry(reaper_repo, tmp_path, monkeypatch):
    """A PRE-FIX trash entry (no ``detached`` key, ``branch`` set) still round-trips.

    Locks the backward-compat guarantee for the ~dozens of legacy branch entries
    already on disk: ``_recover`` must default ``detached`` to False and take the
    ``git worktree add <path> <branch>`` path unchanged.
    """

    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)

    # Simulate the OLD reaper having trashed the branch worktree: move the dir out,
    # prune the registration, and write a LEGACY meta with no ``detached`` key.
    src = reaper_repo.wt_branch_merged
    entry = trash / "wt_branch_merged-20260101"
    subprocess.run(["mv", str(src), str(entry)], check=True)
    _git(reaper_repo.repo, "worktree", "prune")
    (entry / ".trash_meta.json").write_text(
        json.dumps(
            {
                "original_path": str(src),
                "branch": "merged-br",
                "commit": reaper_repo.c0,
                "trashed_at": "2026-01-01T00:00:00+00:00",
            }
        )
    )

    ok = wl._recover("wt_branch_merged", reaper_repo.repo)
    assert ok is True
    assert src.exists()
    # Restored ON the branch (not detached) — the legacy path is unchanged.
    branch = _git(src, "symbolic-ref", "--short", "HEAD").strip()
    assert branch == "merged-br"


def test_recover_dry_run_previews_and_writes_nothing(
    reaper_repo, tmp_path, monkeypatch, capsys
):
    """`--recover --dry-run` previews the recovery and writes nothing (#2188).

    `--dry-run` is honoured by the reap path ("WOULD TRASH ..."), so a recovery
    that silently ignored it performed a full real restore under a flag whose
    documented contract is "Show what would happen without doing it". The
    preview reports in the conditional tense and leaves both sides untouched:
    the destination is not recreated and the trash entry is not consumed.
    """

    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)

    src = reaper_repo.wt_branch_merged
    entry = trash / "wt_branch_merged-20260101"
    subprocess.run(["mv", str(src), str(entry)], check=True)
    _git(reaper_repo.repo, "worktree", "prune")
    (entry / "notes.txt").write_text("untracked")
    (entry / ".trash_meta.json").write_text(
        json.dumps(
            {
                "original_path": str(src),
                "branch": "merged-br",
                "commit": reaper_repo.c0,
                "trashed_at": "2026-01-01T00:00:00+00:00",
            }
        )
    )

    ok = wl._recover("wt_branch_merged", reaper_repo.repo, dry_run=True)
    assert ok is True

    out = capsys.readouterr().out
    assert "WOULD RECOVER" in out
    assert "merged-br" in out
    # Only notes.txt is restorable: checkout recreates tracked files, and `.git`
    # / `.trash_meta.json` are never restored.
    assert "WOULD RESTORE 1 untracked file(s)" in out
    # Nothing was written: destination absent, trash entry intact.
    assert not src.exists()
    assert entry.is_dir()
    assert (entry / ".trash_meta.json").exists()


# ─── detached reap predicate is ancestor-ONLY (Codex P1 findings B & C) ───────


def test_is_merged_detached_merge_commit_kept(reaper_repo):
    """A detached MERGE commit (both parents in main, unique tree, NOT an
    ancestor) must be KEPT. `git cherry` omits merges, so the old patch-id path
    read empty output as "merged" and would wrongly reap unique merge work.
    Ancestor-only detached detection keeps it. (Codex finding C.)
    """
    repo = reaper_repo.repo
    side_tree = _git(repo, "rev-parse", f"{reaper_repo.c_side}^{{tree}}").strip()
    merge = _git(
        repo,
        "commit-tree",
        side_tree,
        "-p",
        reaper_repo.c1,
        "-p",
        reaper_repo.c0,
        "-m",
        "unique-merge",
    ).strip()
    # Sanity: not an ancestor, and git cherry emits nothing (merge omitted).
    not_anc = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", merge, "main"],
        capture_output=True,
    ).returncode
    assert not_anc != 0, "merge commit should not be an ancestor of main"
    assert _git(repo, "cherry", "main", merge).strip() == ""
    assert wl._is_merged(merge, repo, is_branch=False) is False


def test_is_merged_detached_patch_equal_kept(reaper_repo):
    """A detached commit patch-EQUAL to main but NOT an ancestor must be KEPT.
    The old patch-id path counted it merged and reaped it, but it is referenced
    only by the worktree HEAD → GC-fragile in the recovery window. Ancestor-only
    detached detection keeps it. (Codex finding B.)
    """
    repo = reaper_repo.repo
    c1_tree = _git(repo, "rev-parse", f"{reaper_repo.c1}^{{tree}}").strip()
    # Same tree as c1, parent c0, distinct message → distinct sha, patch-equal, not an ancestor.
    patch_equal = _git(
        repo, "commit-tree", c1_tree, "-p", reaper_repo.c0, "-m", "cherrypicked"
    ).strip()
    assert patch_equal != reaper_repo.c1
    # git cherry marks it patch-equal ('-'), i.e. zero unique '+' → old logic said merged.
    assert _git(repo, "cherry", "main", patch_equal).strip().startswith("-")
    assert wl._is_merged(patch_equal, repo, is_branch=False) is False


# ─── recovery preserves uncommitted tracked edits (Codex P1 finding A) ────────


def test_recover_restores_untracked_file(reaper_repo, tmp_path, monkeypatch):
    """Recovery restores UNTRACKED files that the fresh checkout would not recreate.

    This is the recovery contract's positive guarantee (copy-only-missing on the
    recreate path; the reattach path brings the whole tree back). Uncommitted
    tracked edits come back only by reattach — see the tests below.
    """
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")

    wt = reaper_repo.wt_branch_merged
    (wt / "scratch.txt").write_text("untracked scratch\n")  # untracked, absent from the commit

    wl._trash_worktree(_wt_by_path(reaper_repo.repo, wt), reaper_repo.repo, lane="unmerged")
    assert not wt.exists()

    assert wl._recover("wt_branch_merged", reaper_repo.repo) is True
    assert (wt / "scratch.txt").read_text() == "untracked scratch\n", (
        "recovery dropped an untracked file that was in the trash"
    )


def test_recover_does_not_reapply_tracked_modification(
    reaper_repo, tmp_path, monkeypatch, capsys,
):
    """Without its registration, a trashed uncommitted edit to a TRACKED file is
    NOT reapplied — and the recovery SAYS so instead of reporting success.

    copy-only-missing leaves the checked-out (committed) content intact. This LOCKS
    the overlay->copy-only-missing revert: the old filecmp overlay would have
    overwritten the tracked file with the trashed modification. (Codex 444/456.)

    It used to pass silently on the premise that "the reaper only trashes
    worktrees already merged into main", which was false: the unmerged lane
    exists, and a dirty worktree with no commits of its own passed the merge test
    vacuously. So the recovery is now INCOMPLETE and names the kept archive.
    """
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")

    wt = reaper_repo.wt_branch_merged
    committed = (wt / "a.txt").read_text()  # tracked, committed at c0
    (wt / "a.txt").write_text("DIRTY EDIT\n")  # uncommitted tracked modification

    wl._trash_worktree(_wt_by_path(reaper_repo.repo, wt), reaper_repo.repo, lane="unmerged")
    (archive,) = trash.glob("wt_branch_merged*.tar.gz")
    _drop_registration(reaper_repo.repo, wt)  # no registration: reattach impossible
    capsys.readouterr()
    report: dict = {}
    assert wl._recover("wt_branch_merged", reaper_repo.repo, report) is True
    assert (wt / "a.txt").read_text() == committed, (
        "recovery reapplied a trashed tracked modification (overlay behavior)"
    )
    assert report.get("incomplete") is True, report
    out, err = capsys.readouterr()
    assert "NOT restored" in err, err
    assert str(archive) in err, err
    assert f"Archive kept at {archive}" in out, out


def test_skip_locked_worktree(reaper_repo, tmp_path, monkeypatch):
    """A locked (git worktree lock) worktree is never reaped, even when merged."""
    trash = tmp_path / "trash"
    monkeypatch.setattr(wl, "_repo_root", lambda: reaper_repo.repo)
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    monkeypatch.setattr(sys, "argv", ["worktree_lifecycle.py"])

    # merged branch worktree that would otherwise be reaped → lock it
    _git(
        reaper_repo.repo,
        "worktree",
        "lock",
        str(reaper_repo.wt_branch_merged),
        "--reason",
        "protected",
    )

    # sanity: the parser flags it locked
    assert _wt_by_path(reaper_repo.repo, reaper_repo.wt_branch_merged).get("locked") is True

    assert wl.main() == 0
    assert reaper_repo.wt_branch_merged.exists(), "locked worktree must not be reaped"


def test_skip_in_progress_worktree(reaper_repo, tmp_path, monkeypatch):
    """A worktree with a paused Git operation (MERGE_HEAD) is never reaped."""
    trash = tmp_path / "trash"
    monkeypatch.setattr(wl, "_repo_root", lambda: reaper_repo.repo)
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    monkeypatch.setattr(sys, "argv", ["worktree_lifecycle.py"])

    wt = reaper_repo.wt_det_merged  # detached at a merged commit → would be reaped
    # Simulate an in-progress merge: write MERGE_HEAD into the worktree's admin dir.
    admin = _git(wt, "rev-parse", "--absolute-git-dir").strip()
    (Path(admin) / "MERGE_HEAD").write_text(_git(wt, "rev-parse", "HEAD"))
    assert wl._has_in_progress_op(str(wt)) is True

    assert wl.main() == 0
    assert wt.exists(), "worktree with an in-progress git op must not be reaped"


# ─── final class-closing round: symlink-safe recovery + fail-closed + nested ──


def test_recover_restores_untracked_symlink_as_symlink(reaper_repo, tmp_path, monkeypatch):
    """An untracked symlink is restored AS a symlink, not materialized/dropped."""
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")

    wt = reaper_repo.wt_branch_merged
    (wt / "lnk").symlink_to("some/relative/target")  # untracked (dangling) symlink

    # A dirty worktree is archived only on the unmerged lane.
    wl._trash_worktree(_wt_by_path(reaper_repo.repo, wt), reaper_repo.repo, lane="unmerged")
    assert wl._recover("wt_branch_merged", reaper_repo.repo) is True
    restored = wt / "lnk"
    assert restored.is_symlink(), "untracked symlink was not restored as a symlink"
    assert os.readlink(str(restored)) == "some/relative/target"


def test_recover_does_not_write_through_dangling_dest_symlink(tmp_path, monkeypatch):
    """Recovery must NEVER write outside the worktree via a checked-out dest symlink.

    Committed tree has a dangling symlink `esc` -> OUTSIDE; the dirty worktree
    replaced it with a regular file (so the trash holds a regular `esc`). On
    recovery, `git worktree add` restores the committed dangling symlink; the copy
    loop must NOT write the trashed regular file through it to OUTSIDE. (Codex 512.)
    """
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.email", "s@s")
    _git(repo, "config", "user.name", "s")
    outside = tmp_path / "OUTSIDE.txt"  # must never be created
    os.symlink(str(outside), str(repo / "esc"))  # committed symlink -> outside
    _git(repo, "add", "esc")
    _git(repo, "commit", "-qm", "add symlink")
    _git(repo, "branch", "wbr", "HEAD")

    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", str(wt), "wbr")
    (wt / "esc").unlink()
    (wt / "esc").write_text("dirty payload")  # dirty regular file replacing the symlink

    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    wtdict = next(w for w in wl._list_worktrees(repo) if Path(w["path"]) == wt)
    # A dirty worktree is archived only on the unmerged lane.
    wl._trash_worktree(wtdict, repo, lane="unmerged")

    assert wl._recover("wt", repo) is True
    assert not outside.exists(), (
        "recovery wrote through a dangling dest symlink OUTSIDE the worktree"
    )


def test_has_in_progress_op_fails_closed(tmp_path):
    """When git state can't be resolved (non-repo / broken .git), fail CLOSED (True)."""
    d = tmp_path / "notgit"
    d.mkdir()
    assert wl._has_in_progress_op(str(d)) is True


def test_skip_worktree_containing_nested(reaper_repo, tmp_path, monkeypatch):
    """A worktree that CONTAINS another linked worktree is never reaped."""
    trash = tmp_path / "trash"
    monkeypatch.setattr(wl, "_repo_root", lambda: reaper_repo.repo)
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    monkeypatch.setattr(sys, "argv", ["worktree_lifecycle.py"])

    parent = reaper_repo.wt_branch_merged  # merged → would be reaped
    nested = parent / "nested_wt"
    # nested at an UNMERGED commit so it is never independently reaped (deterministic)
    _git(reaper_repo.repo, "worktree", "add", "-q", "--detach", str(nested), reaper_repo.c_side)
    _age_path(parent, 20)
    # _age_path skips '.git', but the nested worktree's gitdir pointer file
    # (nested_wt/.git) stays fresh and keeps the PARENT reading as active — which
    # would mask the guard (the activity check, not the nested guard, would protect
    # the parent). Backdate the nested worktree fully so ONLY the nested guard can
    # keep the parent alive → the test REDs if the guard is removed.
    old = time.time() - 20 * 86400
    for p in nested.rglob("*"):
        with contextlib.suppress(OSError):
            os.utime(p, (old, old), follow_symlinks=False)
    os.utime(nested / ".git", (old, old))

    assert wl.main() == 0
    assert parent.exists(), "worktree containing a nested worktree must not be reaped"


# ─── the guard: no test may write into the real ~/.genesis ───────────────────


def test_every_writable_path_is_redirected_during_tests():
    """Enumerate the module's Path constants; none may point at the real store.

    This is the CLASS fix for a leak that shipped twice. It runs under the
    autouse fixture, so it sees the post-redirect state: a newly added constant
    that nobody added to _WRITABLE_PATH_CONSTANTS still points into the real
    ~/.genesis and fails here, instead of silently polluting an operator's data.
    """
    real = Path.home() / ".genesis"
    leaked = sorted(
        name
        for name, val in vars(wl).items()
        if name.isupper()
        and isinstance(val, Path)
        and (val == real or real in val.parents)
    )
    assert not leaked, (
        f"these module paths still point inside {real} during tests: {leaked}. "
        f"Add them to _WRITABLE_PATH_CONSTANTS if the reaper writes to them."
    )


# ─── the gaps a green suite left open ────────────────────────────────────────
#
# Every one of these covers a defect that a full test run did NOT catch. They are
# grouped because they share a root cause: inserting a COMPRESS step between the
# worktree and its resting place blinded guards written against the pre-compression
# name and shape, and a verify-before-delete that SAMPLED the artifact rather than
# reading it whole was never a verification at all.


def test_a_truncated_archive_is_rejected_and_the_source_survives(
    reaper_repo, tmp_path, monkeypatch,
):
    """B1: verification must read the WHOLE archive, not its first header.

    `tarfile.next()` reads one member header and stops, so gzip's trailing
    CRC32/ISIZE check — the only proof the stream is complete — is never reached.
    MEASURED: a 61-member archive truncated to 50% passed that check while a full
    walk raised EOFError. The source directory was removed immediately after.

    The assertion is the OUTCOME, not the mechanism: whatever the failure mode, a
    bad archive must never be the last copy.
    """
    real_open = wl.tarfile.open

    def truncating_open(name=None, mode="r", **kw):
        tf = real_open(name, mode, **kw)
        if "w" in str(mode):
            orig_close = tf.close

            def close_then_truncate():
                orig_close()
                f = Path(str(name))
                data = f.read_bytes()
                f.write_bytes(data[: len(data) // 2])

            tf.close = close_then_truncate
        return tf

    monkeypatch.setattr(wl.tarfile, "open", truncating_open)

    trash = tmp_path / "trash"
    _run_main(monkeypatch, reaper_repo.repo, trash)

    assert not list(trash.glob("*.tar.gz")), "a corrupt archive must not be kept"
    dirs = [d for d in trash.iterdir() if d.is_dir() and d.name != "logs"]
    assert dirs, "the uncompressed directory must survive a failed archive"
    for d in dirs:
        assert (d / ".trash_meta.json").exists(), "and it must still be recoverable"


def test_a_second_reap_of_the_same_basename_does_not_overwrite_an_archive(
    reaper_repo, tmp_path, monkeypatch,
):
    """B2: the collision guard must see ARCHIVED entries, not just directories.

    `_compress_entry` removes the directory, so `trash_path.exists()` is False for
    every already-archived entry. MEASURED: the loop re-picked the same name and
    `tarfile.open(..., "w:gz")` truncated the existing tarball — a silent,
    irreversible loss inside a module whose contract is that it deletes nothing.

    Two worktrees deliberately share a BASENAME while living under different
    parents, which is the shape that makes this reachable.
    """
    repo = reaper_repo.repo
    trash = tmp_path / "trash"
    wl_trash = trash

    first = tmp_path / "alpha" / "dup"
    second = tmp_path / "beta" / "dup"
    for i, (path, branch) in enumerate(((first, "dup-a"), (second, "dup-b"))):
        path.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "branch", branch, reaper_repo.c0)  # merged: ancestor of main
        _git(repo, "worktree", "add", "-q", str(path), branch)
        (path / f"marker{i}.txt").write_text(f"worktree {i}")
        _age_path(path, 20)

    monkeypatch.setattr(wl, "TRASH_DIR", wl_trash)
    monkeypatch.setattr(wl, "TOMBSTONE_INDEX", trash / "tomb.jsonl")
    wl_trash.mkdir(parents=True, exist_ok=True)

    worktrees = wl._list_worktrees(repo)
    for path in (first, second):
        wt = next(w for w in worktrees if Path(w["path"]) == path)
        cls = wl._classify(wt, worktrees, repo)
        # The lane main() passes for this classification.
        wl._trash_worktree(
            cls, repo, lane="merged" if cls["merged"] else "unmerged",
            merge_method=cls["merge_method"],
        )

    archives = sorted(trash.glob("dup-*.tar.gz"))
    assert len(archives) == 2, (
        f"each reap needs its own archive; got {[a.name for a in archives]}"
    )
    # And the first one still holds ITS content, not the second's.
    import tarfile as _tf

    names = set()
    for a in archives:
        with _tf.open(a, "r:gz") as fh:
            names |= {Path(m.name).name for m in fh.getmembers()}
    assert {"marker0.txt", "marker1.txt"} <= names, (
        f"both worktrees' content must survive; archive holds {sorted(names)}"
    )


def test_an_archive_with_an_absolute_symlink_round_trips(
    reaper_repo, tmp_path, monkeypatch,
):
    """B3: recovery must survive our own `secrets.env -> /abs/path` convention.

    `extractall(filter="data")` raises AbsoluteLinkError on the first absolute
    link and ABORTS PARTWAY, leaving a directory that looks restored and is not.
    MEASURED 2026-09-10: 3 of the 48 worktrees due for archiving carry exactly
    that link, so this is a live path, not a hypothetical one.
    """
    wt = reaper_repo.wt_branch_merged
    link = wt / "secrets.env"
    # Any ABSOLUTE target reproduces this: the filter refuses the link by its
    # shape, never by what it points at, and the target need not exist. Kept
    # install-generic on purpose — a real home path in a fixture is a portability
    # hit and puts a username in the public repo for no test value.
    abs_target = "/opt/genesis-fixture/secrets.env"
    os.symlink(abs_target, link)
    (wt / "untracked-note.txt").write_text("keep me")
    _age_path(wt, 20)

    trash = tmp_path / "trash"
    _run_main(monkeypatch, reaper_repo.repo, trash)
    assert not wt.exists()
    assert list(trash.glob("wt_branch_merged-*.tar.gz")), "should have archived"

    assert wl._recover("wt_branch_merged", reaper_repo.repo) is True
    assert wt.exists(), "recovery must restore the worktree"
    assert (wt / "untracked-note.txt").exists(), (
        "a partial extraction would drop members after the absolute link"
    )
    restored = wt / "secrets.env"
    assert restored.is_symlink(), "the link must come back AS a link, not a copy"
    assert os.readlink(restored) == abs_target


def test_a_non_utf8_diff_does_not_abort_the_run(reaper_repo, tmp_path, monkeypatch):
    """S1: UnicodeDecodeError is a ValueError, outside every except tuple.

    It propagated out of main(), so one worktree holding a latin-1 file stopped
    every worktree after it from being processed — and disk_hygiene.sh swallows
    the traceback into a single `|| echo` line, so nobody would see why.
    """
    wt = reaper_repo.wt_branch_merged
    f = wt / "latin.txt"
    f.write_bytes(b"caf\xe9 non-utf8 \xe9\xe8\xea\n")  # tracked + modified
    _git(wt, "add", "latin.txt")
    _git(wt, "commit", "-q", "-m", "add latin file")
    f.write_bytes(b"caf\xe9 CHANGED \xe9\xe8\xea\n")  # now dirty, non-UTF-8 diff
    _age_path(wt, 20)

    trash = tmp_path / "trash"
    rc = _run_main(monkeypatch, reaper_repo.repo, trash)  # must not raise
    assert rc == 0

    # And the other worktrees were still processed — the real damage was the
    # silent truncation of the run, not the one failed patch.
    assert not reaper_repo.wt_det_unmerged.exists(), (
        "worktrees after the failing one must still be reaped"
    )


def test_dry_run_writes_nothing_at_all(reaper_repo, tmp_path, monkeypatch):
    """S5: --dry-run's entire contract is that it changes nothing on disk."""
    trash = tmp_path / "trash"
    cache = tmp_path / "board.json"
    monkeypatch.setattr(wl, "BOARD_CACHE", cache)
    _run_main(monkeypatch, reaper_repo.repo, trash,
              argv=("worktree_lifecycle.py", "--dry-run"))

    assert not cache.exists(), "--dry-run must not publish the board cache"
    assert reaper_repo.wt_branch_merged.exists(), "--dry-run must not reap"
    assert not list(trash.glob("*.tar.gz"))


def test_a_worktree_that_becomes_active_mid_run_is_not_reaped(
    reaper_repo, tmp_path, monkeypatch,
):
    """S2: liveness must be re-checked at ACT time, not only at classify time.

    Classification now happens for every worktree up front (measured 19-41s over
    191), and archiving adds seconds each, so the window between "nothing is using
    this" and the move is minutes. Someone opening an old worktree during the scan
    is precisely what the process check exists to protect.
    """
    calls = {"n": 0}
    target = str(reaper_repo.wt_branch_merged)
    real = wl._find_processes_in_dir

    def busy_on_second_look(path):
        if path == target:
            calls["n"] += 1
            return [] if calls["n"] == 1 else [999999]  # idle at classify, busy at reap
        return real(path)

    monkeypatch.setattr(wl, "_find_processes_in_dir", busy_on_second_look)
    trash = tmp_path / "trash"
    _run_main(monkeypatch, reaper_repo.repo, trash)

    assert calls["n"] >= 2, "the reap path must re-check liveness independently"
    assert reaper_repo.wt_branch_merged.exists(), (
        "a worktree that became busy after classification must be left alone"
    )
    assert not list(trash.glob("wt_branch_merged-*")), "and nothing of it stored"


def test_no_network_never_publishes_the_shared_board(reaper_repo, tmp_path, monkeypatch):
    """A degraded classification must not become the board other surfaces read.

    --no-network skips the gh PR check, which can only demote a merged branch to
    "unmerged". Harmless for the caller who asked for it; corrosive as SHARED
    state, because neither the session-start block nor the dashboard can tell a
    degraded board from a current one. MEASURED on the real tree: the degraded
    run reported 42 at-risk where the complete one reported 11.
    """
    cache = tmp_path / "board.json"
    monkeypatch.setattr(wl, "BOARD_CACHE", cache)
    _run_main(
        monkeypatch, reaper_repo.repo, tmp_path / "trash",
        argv=("worktree_lifecycle.py", "--report-json", "--no-network"),
    )
    assert not cache.exists(), "--no-network must leave the shared board alone"


def test_a_network_complete_report_does_publish(reaper_repo, tmp_path, monkeypatch):
    """The negative control — otherwise the test above passes on a broken writer."""
    cache = tmp_path / "board.json"
    monkeypatch.setattr(wl, "BOARD_CACHE", cache)
    _run_main(
        monkeypatch, reaper_repo.repo, tmp_path / "trash",
        argv=("worktree_lifecycle.py", "--report-json"),
    )
    assert cache.exists(), "a complete classification SHOULD be published"


def test_archiving_leaves_the_registration_and_recovery_clears_it(
    reaper_repo, tmp_path, monkeypatch, capsys
):
    """The whole point of this split, in one test.

    Archiving no longer prunes, because pruning drops the per-worktree HEAD and
    for a detached worktree that ref is the only thing keeping its commits
    reachable — unsafe until the archive carries its own copy of the history.
    So the registration is expected to SURVIVE the reap.

    And that is exactly what breaks recovery if nothing clears it: `git worktree
    add` refuses a path that is still registered ("missing but already
    registered"), and `_recover` would fall through to its plain-directory
    fallback, producing a tree that is not a git worktree at all — the failure
    the fallback exists to avoid rather than to cause.

    Both halves are asserted here, because either alone passes for the wrong
    reason: the registration surviving is only correct if recovery still returns
    a REAL worktree, and recovery working proves nothing if the registration was
    silently pruned after all.
    """
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")

    wt = reaper_repo.wt_branch_merged
    wl._trash_worktree(_wt_by_path(reaper_repo.repo, wt), reaper_repo.repo)

    # 1. The registration SURVIVES the archive. `git worktree list` still names
    #    the path even though the directory is now a tarball.
    listed = _git(reaper_repo.repo, "worktree", "list", "--porcelain")
    assert str(wt) in listed, (
        "the registration was pruned at archive time — the commits an archive "
        "refers to would be collectable"
    )

    # 2. Recovery clears it and rebuilds a REAL worktree, not the fallback.
    #
    # Keyed on the RECOVERY PATH TAKEN, not on whether `git status` works
    # afterwards. That distinction was found by mutation: with nothing pruning
    # anywhere, the admin directory also survives, so the plain-directory
    # fallback leaves a `.git` file still pointing at a valid admin dir and
    # `git status` succeeds inside it. A status check therefore passes for BOTH
    # outcomes and discriminates nothing. The message the function prints when
    # it falls back is the only thing that actually differs.
    assert wl._recover("wt_branch_merged", reaper_repo.repo) is True
    out = capsys.readouterr().out
    assert "not git worktree" not in out, (
        "recovery fell through to its plain-directory fallback — `git worktree "
        "add` refused the still-registered path, so nothing cleared it"
    )
    assert (wt / ".git").exists(), "recovery produced no .git at all"


def test_a_dangling_internal_name_symlink_is_not_written_through(
    reaper_repo, tmp_path, monkeypatch,
):
    """A DANGLING symlink is a directory entry that `Path.exists()` calls absent.

    `.dirty.patch` is not a reserved name, so the archive path already avoided
    overwriting a real one. It resolved the collision with `Path.exists()`, which
    follows the link -- so a DANGLING `.dirty.patch` symlink read as "no
    collision", the canonical name was kept, and the `os.open(O_CREAT)` below
    FOLLOWED the link and created its target, which can sit anywhere on the
    filesystem. MEASURED before the fix, in a scratch tree:
        os.path.lexists -> True, Path.exists -> False
        os.open(..., O_CREAT|O_TRUNC) created the outside file
    For a module whose contract is that it deletes nothing, writing a file
    OUTSIDE the tree it was handed is the contract breaking in the other
    direction.
    """
    repo = reaper_repo.repo
    trash = tmp_path / "trash"
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "TOMBSTONE_INDEX", trash / "tomb.jsonl")
    trash.mkdir(parents=True, exist_ok=True)

    wt = reaper_repo.wt_branch_merged
    # Uncommitted tracked work, so a recovery patch is actually produced.
    (wt / "a.txt").write_text("locally modified\n")

    outside = tmp_path / "OUTSIDE_TARGET.txt"
    os.symlink(str(outside), str(wt / ".dirty.patch"))
    assert not outside.exists(), "precondition: the symlink target does not exist"
    _age_path(wt, 20)

    worktrees = wl._list_worktrees(repo)
    entry = next(w for w in worktrees if Path(w["path"]) == wt)
    cls = wl._classify(entry, worktrees, repo)
    # The lane main() passes for this classification.
    wl._trash_worktree(
        cls, repo, lane="merged" if cls["merged"] else "unmerged",
        merge_method=cls["merge_method"],
    )

    assert not outside.exists(), (
        "the recovery patch was written THROUGH a dangling symlink and landed "
        f"outside the worktree at {outside}"
    )

    import tarfile as _tf

    # THE COLLISION CHECK ITSELF must have seen the dangling entry. Asserting
    # only "the outside file was not created" is BLIND: the O_NOFOLLOW guard at
    # the write closes that hole on its own, so the assertion above passes with
    # this check reverted. MEASURED by mutation -- the test stayed green until
    # this line existed. The two guards answer different questions and each needs
    # its own witness.
    # (asserted against the archive's members below, once it is opened)

    archives = sorted(trash.glob("*.tar.gz"))
    assert archives, "the worktree should still have been archived"
    with _tf.open(archives[0], "r:gz") as fh:
        members = {m.name.split("/", 1)[-1]: m for m in fh.getmembers()}
    assert ".dirty.patch" in members, "the user's own entry must survive in the archive"
    assert members[".dirty.patch"].issym(), "and it must still be their symlink"
    assert ".dirty.patch.archived-1" in members, (
        "the collision check did not see the dangling .dirty.patch symlink, so the "
        "recovery patch claimed the canonical name"
    )


def test_a_dangling_trash_meta_symlink_is_preserved(reaper_repo, tmp_path, monkeypatch):
    """Same class, other name. A dangling `.trash_meta.json` symlink read as
    absent, so `rename` replaced the user's entry instead of moving it aside."""
    repo = reaper_repo.repo
    trash = tmp_path / "trash"
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "TOMBSTONE_INDEX", trash / "tomb.jsonl")
    trash.mkdir(parents=True, exist_ok=True)

    wt = reaper_repo.wt_det_merged
    os.symlink(str(tmp_path / "NOWHERE.json"), str(wt / ".trash_meta.json"))
    _age_path(wt, 20)

    worktrees = wl._list_worktrees(repo)
    entry = next(w for w in worktrees if Path(w["path"]) == wt)
    cls = wl._classify(entry, worktrees, repo)
    # The lane main() passes for this classification.
    wl._trash_worktree(
        cls, repo, lane="merged" if cls["merged"] else "unmerged",
        merge_method=cls["merge_method"],
    )

    import tarfile as _tf

    archives = sorted(trash.glob("*.tar.gz"))
    assert archives, "the worktree should still have been archived"
    with _tf.open(archives[0], "r:gz") as fh:
        names = {m.name.split("/", 1)[-1] for m in fh.getmembers()}
    assert ".trash_meta.json.from-worktree-1" in names, (
        "the user's own .trash_meta.json was destroyed rather than kept aside"
    )
    assert ".trash_meta.json" in names, "and ours must take the canonical name"


def test_the_patch_write_refuses_to_follow_a_symlink_the_check_missed(
    reaper_repo, tmp_path, monkeypatch,
):
    """The second guard, tested ALONE.

    The collision check answers "is this name taken"; the open answers "am I
    about to write through somebody's symlink". They are not the same question,
    and the gap between them is a real window -- the entry can appear between the
    check and the write. Here the check is forced blind so only O_NOFOLLOW is
    left standing.
    """
    repo = reaper_repo.repo
    trash = tmp_path / "trash"
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "TOMBSTONE_INDEX", trash / "tomb.jsonl")
    trash.mkdir(parents=True, exist_ok=True)

    wt = reaper_repo.wt_branch_merged
    (wt / "a.txt").write_text("locally modified\n")
    outside = tmp_path / "OUTSIDE_TARGET_2.txt"
    os.symlink(str(outside), str(wt / ".dirty.patch"))
    _age_path(wt, 20)

    real_lexists = os.path.lexists
    monkeypatch.setattr(
        os.path,
        "lexists",
        lambda q: False if str(q).endswith(".dirty.patch") else real_lexists(q),
    )

    worktrees = wl._list_worktrees(repo)
    entry = next(w for w in worktrees if Path(w["path"]) == wt)
    cls = wl._classify(entry, worktrees, repo)
    # The lane main() passes for this classification.
    wl._trash_worktree(
        cls, repo, lane="merged" if cls["merged"] else "unmerged",
        merge_method=cls["merge_method"],
    )

    assert not outside.exists(), (
        "with the collision check blind, the open FOLLOWED the symlink and "
        f"created {outside} outside the tree"
    )

    # POSITIVE WITNESSES. "No outside file appeared" passes vacuously for any
    # change that never reaches the write at all -- a reap that skipped, or an
    # empty patch. MEASURED: with the patch text forced empty, the assertion
    # above still passed. So prove the write was REACHED and that it refused.
    import tarfile as _tf

    archives = sorted(trash.glob("*.tar.gz"))
    assert archives, "the worktree was not archived at all, so nothing was written"
    with _tf.open(archives[0], "r:gz") as fh:
        members = {m.name.split("/", 1)[-1]: m for m in fh.getmembers()}
    assert ".dirty.patch.archived-1" not in members, (
        "the collision check was not actually blinded, so this test is measuring "
        "the other guard"
    )
    assert ".dirty.patch" in members and members[".dirty.patch"].issym(), (
        "the user's symlink must still be the entry the write refused to follow"
    )


def _is_locked(repo, wt_path) -> bool:
    """True when git still holds a lock on this worktree's registration."""
    out = _git(repo, "worktree", "list", "--porcelain")
    block, found = [], False
    for line in out.splitlines():
        if line.startswith("worktree "):
            if found:
                break
            block, found = [], line[len("worktree "):] == str(wt_path)
        if found:
            block.append(line)
    return any(ln == "locked" or ln.startswith("locked ") for ln in block)


def test_a_failed_recovery_leaves_the_history_anchor_in_place(
    reaper_repo, tmp_path, monkeypatch,
):
    """Recovery unlocks the registration, and that lock IS the anchor.

    Archiving locks the worktree's registration, and the lock is the only thing
    keeping the archived commits reachable -- `git worktree prune` and `git gc`
    both leave a LOCKED registration alone and both remove an unlocked one.
    Recovery has to release it so `git worktree add --force` can take the path
    over. When everything after that fails, an earlier version returned with the
    registration still unlocked, so the tarball sat in the trash pointing at
    commits the next gc could collect.

    The same path also ran a repo-wide `git worktree prune`, which is harmless to
    every OTHER archive -- theirs are locked -- and fatal to this one, whose lock
    had just been released.

    REACHING THE PATH IS THE HARD PART, and the first version of this test did
    not: occupying the destination trips an "already exists" check that returns
    BEFORE the unlock, so the lock was still held for trivial reasons and the
    test passed against a `_relock` that did nothing. Both the checkout and the
    fallback copy have to fail, with the destination free, to land on a return
    that the unlock precedes.
    """
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")

    wt = reaper_repo.wt_branch_merged
    wl._trash_worktree(_wt_by_path(reaper_repo.repo, wt), reaper_repo.repo)
    assert not wt.exists()
    assert _is_locked(reaper_repo.repo, wt), "precondition: archiving locks the anchor"

    real_run = subprocess.run

    def _add_always_fails(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["git", "worktree", "add"]:
            return subprocess.CompletedProcess(cmd, 1, "", "simulated add failure")
        return real_run(cmd, *args, **kwargs)

    def _copy_always_fails(*_a, **_k):
        raise OSError("simulated copy failure")

    monkeypatch.setattr(subprocess, "run", _add_always_fails)
    monkeypatch.setattr(wl.shutil, "copytree", _copy_always_fails)
    # The unlock lives on the RECREATE path. Reattach takes precedence and places
    # the tree with a rename, so make it impossible the way a real archive can:
    # its `.git` pointer is unusable while the locked registration survives.
    monkeypatch.setattr(wl, "_reattach_target", lambda *_a: ("absent", None))

    assert wl._recover("wt_branch_merged", reaper_repo.repo) is False

    assert _is_locked(reaper_repo.repo, wt), (
        "recovery failed and left the registration UNLOCKED — the archive's "
        "commits are now one prune or gc away from being collectable"
    )


def test_a_successful_recovery_still_works(reaper_repo, tmp_path, monkeypatch):
    """The control that moves. A re-lock on every failure path is worthless if it
    also fires on success, or if dropping the repo-wide prune broke recovery."""
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")

    wt = reaper_repo.wt_branch_merged
    (wt / "scratch.txt").write_text("untracked scratch\n")
    # A dirty worktree is archived only on the unmerged lane.
    wl._trash_worktree(_wt_by_path(reaper_repo.repo, wt), reaper_repo.repo, lane="unmerged")

    assert wl._recover("wt_branch_merged", reaper_repo.repo) is True
    assert (wt / "scratch.txt").read_text() == "untracked scratch\n"
    assert not _is_locked(reaper_repo.repo, wt), (
        "a SUCCESSFUL recovery must leave a normal, unlocked worktree"
    )


def test_an_edit_below_the_sampled_depth_counts_as_activity(reaper_repo, tmp_path):
    """A worktree being actively edited must not read as idle.

    `_last_activity_time` walks the root and TWO levels. Modifying a file
    updates that file's mtime and NEVER its ancestors', and nearly all source in
    this repo lives below the sampled depth — so an actively developed worktree
    reported as weeks idle and became eligible for archiving.

    MEASURED against the pre-fix helper: backdate a worktree 19 days, edit
    `src/genesis/memory/store.py`, and it still reports 19.0 days. The control
    is what hid it — editing a depth-1 file like `README.md` always reported
    0.0, so the obvious test passed.
    """
    wt = reaper_repo.wt_branch_merged
    deep = wt / "src" / "genesis" / "memory"
    deep.mkdir(parents=True, exist_ok=True)
    (deep / "store.py").write_text("original\n")
    _age_path(wt, 19)

    # Precondition: the shallow walk alone must still call this idle, otherwise
    # the fixture is not exercising the gap and the assertion below is vacuous.
    assert (time.time() - os.path.getmtime(wt)) / 86400 > 10

    (deep / "store.py").write_text("EDITED\n")
    now = time.time()
    os.utime(deep / "store.py", (now, now))
    # Ancestors stay backdated, which is what a real edit looks like.
    for ancestor in (deep, deep.parent, deep.parent.parent, wt):
        os.utime(ancestor, (now - 19 * 86400, now - 19 * 86400))

    age_days = (time.time() - wl._last_activity_time(str(wt))) / 86400
    assert age_days < 1, (
        f"an edit at depth 3 left the worktree reading as {age_days:.1f} days "
        "idle — it would be archived while someone is working in it"
    )


def test_an_untouched_worktree_still_reads_as_idle(reaper_repo, tmp_path):
    """The control that moves, and the reason the commit timestamp was rejected.

    Consulting git must not make everything look busy. An aged worktree with a
    clean tree stays idle — including one whose HEAD commit is recent, which is
    every worktree freshly cut from the mainline. Keying on the commit time
    instead of on edits made exactly those read as active forever, and nine
    tests failed on it.
    """
    wt = reaper_repo.wt_branch_merged
    _age_path(wt, 19)
    age_days = (time.time() - wl._last_activity_time(str(wt))) / 86400
    assert age_days > 10, (
        f"a clean, aged worktree reported {age_days:.1f} days — consulting git "
        "made an idle worktree look active, so nothing would ever be reclaimed"
    )


# ─── dry-run preview agrees with what recovery would do (Devin round on #2206) ─


def _preview_fixture(tmp_path: Path, setup) -> tuple[Path, Path, str]:
    """A repo whose committed tree `setup(repo)` builds, and an empty directory
    trash entry pointing at that commit. Returns (repo, entry, commit)."""

    repo = tmp_path / "prev_repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.email", "s@s")
    _git(repo, "config", "user.name", "s")
    setup(repo)
    _git(repo, "commit", "-q", "-m", "tree")
    commit = _git(repo, "rev-parse", "HEAD").strip()
    entry = tmp_path / "trash" / "entry-20260101"
    entry.mkdir(parents=True)
    (entry / ".trash_meta.json").write_text(
        json.dumps({"original_path": str(tmp_path / "gone"), "commit": commit, "detached": True})
    )
    return repo, entry, commit


def _links(repo: Path, links: dict[str, str]) -> None:
    for name, target in links.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, repo / name)
        _git(repo, "add", name)


def _restore_count(capsys) -> str:
    out = capsys.readouterr().out
    return next(line for line in out.splitlines() if "WOULD RESTORE" in line)


def test_preview_carries_the_suffix_through_link_hops(tmp_path, capsys):
    """`a -> b/sub`, `b -> c`, `c/sub -> <outside>`: realpath of `a` leaves the
    worktree, so recovery skips `a/file` and the preview must not count it."""
    outside = tmp_path / "outside"
    outside.mkdir()
    repo, entry, _ = _preview_fixture(
        tmp_path,
        lambda r: _links(r, {"a": "b/sub", "b": "c", "c/sub": str(outside)}),
    )
    (entry / "a").mkdir()
    (entry / "a" / "file").write_text("x")
    assert wl._describe_recovery(entry, repo) is True
    assert "WOULD RESTORE 0 untracked" in _restore_count(capsys)


def test_preview_resolves_the_stored_files_own_path_not_just_the_link(tmp_path, capsys):
    """`a -> b` stays inside, but `b/x -> <outside>`: stored `a/x/file` resolves
    through BOTH links. Checking only the tracked ancestor `a` misses `b/x`."""
    outside = tmp_path / "outside"
    outside.mkdir()
    repo, entry, _ = _preview_fixture(
        tmp_path, lambda r: _links(r, {"a": "b", "b/x": str(outside)})
    )
    (entry / "a" / "x").mkdir(parents=True)
    (entry / "a" / "x" / "file").write_text("x")
    assert wl._describe_recovery(entry, repo) is True
    assert "WOULD RESTORE 0 untracked" in _restore_count(capsys)


def test_preview_counts_a_file_behind_an_in_tree_link(tmp_path, capsys):
    """Control for the two above: a link chain that stays inside the worktree
    does not stop the file being restored."""
    repo, entry, _ = _preview_fixture(tmp_path, lambda r: _links(r, {"a": "b/sub", "b": "c"}))
    (entry / "a").mkdir()
    (entry / "a" / "file").write_text("x")
    assert wl._describe_recovery(entry, repo) is True
    assert "WOULD RESTORE 1 untracked" in _restore_count(capsys)


def test_preview_treats_a_submodule_gitlink_as_a_directory(tmp_path, capsys):
    """A gitlink is checked out as a directory, so a stored file under it is
    restorable, not a collision with a tracked file."""

    def setup(r: Path) -> None:
        (r / "f").write_text("f")
        _git(r, "add", "f")
        _git(r, "commit", "-q", "-m", "base")
        sha = _git(r, "rev-parse", "HEAD").strip()
        _git(r, "update-index", "--add", "--cacheinfo", f"160000,{sha},sub")

    repo, entry, _ = _preview_fixture(tmp_path, setup)
    (entry / "sub").mkdir()
    (entry / "sub" / "file").write_text("x")
    assert wl._describe_recovery(entry, repo) is True
    out = _restore_count(capsys)
    assert "WOULD RESTORE 1 untracked" in out


def test_preview_refuses_an_archive_whose_only_metadata_is_nested(tmp_path, capsys):
    """Recovery requires `.trash_meta.json` at the archive's inner root; a
    worktree's own nested file of that name must not stand in for it."""
    import io
    import tarfile

    repo, _, commit = _preview_fixture(tmp_path, lambda r: _links(r, {"l": "x"}))
    archive = tmp_path / "trash" / "arch-20260101.tar.gz"
    body = json.dumps({"original_path": str(tmp_path / "gone"), "commit": commit}).encode()
    with tarfile.open(archive, "w:gz") as tf:
        info = tarfile.TarInfo("arch/deep/.trash_meta.json")
        info.size = len(body)
        tf.addfile(info, io.BytesIO(body))
    assert wl._describe_recovery(archive, repo) is False
    assert "No .trash_meta.json" in capsys.readouterr().err


# ─── a merge verdict never covers uncommitted work ───────────────────────────


@pytest.mark.parametrize("which", ["wt_branch_merged", "wt_det_merged"])
def test_uncommitted_work_on_a_zero_commit_worktree_is_not_on_the_merged_clock(
    reaper_repo,
    tmp_path,
    monkeypatch,
    which,
):
    """A worktree whose tip is a main commit has merged NOTHING.

    `merge-base --is-ancestor` passes for it anyway, so it was classed MERGED
    and archived at 7 days. That is the short clock meant for work that is
    already in main, but here the uncommitted edits were the only copy. MEASURED
    on a live install, 2026-10-01: 14 of 241 archives were merged-lane with an
    ancestor tip, all 14 on main's first-parent line, and 10 of them were dirty.
    Both fixtures qualify: `merged-br` sits at c0 with no commit of its own, and
    the detached one is checked out at c0.
    """
    repo = reaper_repo.repo
    wt = getattr(reaper_repo, which)
    (wt / "a.txt").write_text("uncommitted work\n")
    _age_path(wt, 10)  # past MERGED_STALE_DAYS, short of UNMERGED_STALE_DAYS

    worktrees = wl._list_worktrees(repo)
    cls = wl._classify(_wt_by_path(repo, wt), worktrees, repo)
    assert cls["state"] == wl.STATE_AT_RISK, cls
    assert cls["merged"] is False and cls["merge_method"] == "", cls
    assert "uncommitted changes on work merged via ancestor" in cls["reason"], cls

    trash = tmp_path / "trash"
    assert _run_main(monkeypatch, repo, trash) == 0
    assert wt.exists(), f"{which} holds only uncommitted work and was archived on the merged clock"
    assert not list(trash.glob(f"{which}-*"))


def test_a_dirty_branch_stacked_on_a_squash_merged_pr_waits_the_long_window(
    reaper_repo,
    tmp_path,
):
    """The patch-id verdict is just as blind to uncommitted work.

    A follow-up branch cut from a PR's head after main SQUASH-merged that PR has
    no commits of its own either, but its tip is not on main at all, so the
    ancestry test fails and `git cherry` answers "patch-id". A rule that looked
    only at the ancestor verdict would archive it at 7 days while dirty; MEASURED
    in a scratch repository.
    """
    repo = reaper_repo.repo
    _git(repo, "switch", "-qc", "pr", "main")
    (repo / "p.txt").write_text("pr work\n")
    _git(repo, "add", "p.txt")
    _git(repo, "commit", "-qm", "pr work")
    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "--squash", "-q", "pr")
    _git(repo, "commit", "-qm", "squash pr")
    wt = tmp_path / "wt_followup"
    _git(repo, "worktree", "add", "-q", "-b", "followup", str(wt), "pr")
    (wt / "edit.txt").write_text("uncommitted follow-up\n")
    _age_path(wt, 10)

    cls = wl._classify(_wt_by_path(repo, wt), wl._list_worktrees(repo), repo, allow_network=False)
    assert cls["state"] == wl.STATE_AT_RISK, cls
    assert "merged via patch-id" in cls["reason"], cls


def test_only_clean_merged_work_drains_on_the_merged_clock(reaper_repo, tmp_path, monkeypatch):
    """The control, and it has to MOVE in both directions at 10 days.

    * a branch with a real commit merged into main through a merge commit, left
      CLEAN: it holds nothing main lacks, so it is reaped at the merged threshold;
    * the same shape with a leftover uncommitted edit: no merge verdict covers
      that edit, so it waits the unmerged window and reports as at-risk;
    * a CLEAN zero-commit worktree still drains at 7 days and stays out of the
      at-risk set.
    Fails if the rule is widened to every merged worktree (the clean ones stop
    draining), or narrowed to an ancestor tip on main's first-parent line (the
    dirty merge-commit worktree drains). Narrowing to the ancestor verdict alone
    is caught by the squash-stacked test instead.
    """
    import json

    repo = reaper_repo.repo

    def merged_worktree(name: str, branch: str) -> Path:
        path = tmp_path / name
        _git(repo, "worktree", "add", "-q", "-b", branch, str(path), "main")
        (path / f"{branch}.txt").write_text("real work\n")
        _git(path, "add", f"{branch}.txt")
        _git(path, "commit", "-qm", f"real work {branch}")
        _git(repo, "merge", "--no-ff", "-q", "-m", f"merge {branch}", branch)
        return path

    clean = merged_worktree("wt_real_clean", "real-clean")
    dirty = merged_worktree("wt_real_dirty", "real-dirty")
    (dirty / "a.txt").write_text("leftover uncommitted edit\n")

    for p in (
        clean,
        dirty,
        reaper_repo.wt_branch_merged,
        reaper_repo.wt_det_merged,
        reaper_repo.wt_det_unmerged,
    ):
        _age_path(p, 10)

    dirty_cls = wl._classify(_wt_by_path(repo, dirty), wl._list_worktrees(repo), repo)
    assert dirty_cls["state"] == wl.STATE_AT_RISK, dirty_cls

    trash = tmp_path / "trash"
    assert _run_main(monkeypatch, repo, trash) == 0

    assert not clean.exists(), "clean merged work past 7 days must still be reaped"
    assert dirty.exists(), "merged work with an uncommitted edit must wait the long window"
    assert not reaper_repo.wt_branch_merged.exists(), (
        "a CLEAN zero-commit worktree has nothing to lose and stays on the merged clock"
    )
    assert reaper_repo.wt_det_unmerged.exists(), "the unmerged control must be kept"
    lanes = {
        json.loads(f.read_text())["original_path"].rsplit("/", 1)[-1]: json.loads(f.read_text())[
            "lane"
        ]
        for f in trash.glob("*.meta.json")
    }
    assert lanes.get("wt_real_clean") == "merged", lanes
    assert lanes.get("wt_branch_merged") == "merged", lanes
    assert "wt_real_dirty" not in lanes, lanes


@pytest.mark.parametrize("name_bytes", [b"bad-\xff.txt", None])
def test_a_non_utf8_name_does_not_end_the_scan(reaper_repo, tmp_path, monkeypatch, name_bytes):
    """A raw non-UTF-8 name reaches the scan two ways, and both used to abort it.

    With `core.quotePath=false` git prints a FILENAME raw, through `git status`
    (the dirty check and the activity probe). A worktree whose own NAME is not
    UTF-8 puts those bytes in the admin-directory path that the in-progress
    probe prints. A strict decode raised out of the scan, which nothing catches,
    so one such worktree ended the whole run. Driven through `_classify` and
    `main`. `name_bytes=None` is the worktree-name case. pytest's captured
    stdout tolerates the surrogates a log line then carries, so the printing
    half is pinned separately by the subprocess test below.
    """
    repo = reaper_repo.repo
    _git(repo, "config", "core.quotePath", "false")
    if name_bytes is None:
        wt = Path(os.fsdecode(os.fsencode(str(tmp_path)) + b"/wt-\xff"))
        _git(repo, "worktree", "add", "-q", "--detach", str(wt), "main")
        (wt / "edit.txt").write_text("uncommitted\n")
    else:
        wt = reaper_repo.wt_det_merged
        (wt / os.fsdecode(name_bytes)).write_text("x\n")
    _age_path(wt, 10)

    cls = wl._classify(_wt_by_path(repo, wt), wl._list_worktrees(repo), repo, allow_network=False)
    assert cls["dirty"] is True, cls
    assert cls["state"] == wl.STATE_AT_RISK, cls

    trash = tmp_path / "trash"
    assert _run_main(monkeypatch, repo, trash) == 0
    assert wt.exists()


def test_every_text_mode_subprocess_call_states_how_it_decodes():
    """git echoes branch and worktree names in its output and its errors, and
    those names can hold bytes that are not UTF-8. A strict decode raises
    UnicodeDecodeError, which nothing on the scan or recovery path catches, so
    every text-mode call in the script must say how it decodes."""
    import ast

    strict, checked = [], 0
    for node in ast.walk(ast.parse(_SCRIPT.read_text())):
        if not isinstance(node, ast.Call):
            continue
        kw = {k.arg: k.value for k in node.keywords if k.arg}
        text = kw.get("text")
        if isinstance(text, ast.Constant) and text.value is True:
            checked += 1
            if "errors" not in kw:
                strict.append(node.lineno)
    assert checked >= 5, f"the walk found only {checked} text-mode calls; it is not seeing the script"
    assert strict == [], f"text-mode calls with a strict decode at lines {strict}"


def test_an_archive_whose_names_are_not_utf8_can_be_recovered(reaper_repo, tmp_path, monkeypatch):
    """The scan no longer crashes on such a worktree, so it can now be archived,
    which makes recovering it reachable for the first time. Recreating the
    worktree echoes the branch name, and a strict decode of that output raised
    after the checkout and before the untracked files were copied back."""
    repo = reaper_repo.repo
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    raw = b"bad-\xff"
    wt = Path(os.fsdecode(os.fsencode(str(tmp_path)) + b"/" + raw))
    _git(repo, "worktree", "add", "-q", "-b", os.fsdecode(raw), str(wt), reaper_repo.c0)
    (wt / "untracked.txt").write_text("only here\n")

    # A dirty worktree is archived only on the unmerged lane.
    assert wl._trash_worktree(_wt_by_path(repo, wt), repo, lane="unmerged") is True
    assert not wt.exists()
    assert wl._recover(wt.name, repo) is True
    assert (wt / "untracked.txt").read_text() == "only here\n"


def test_deleting_a_deep_tracked_file_counts_as_recent_activity(reaper_repo, tmp_path):
    """A deleted path has no mtime of its own, so the activity probe skipped it,
    and the shallow walk does not reach a file three directories down. An old
    worktree whose only recent change was such a deletion kept its old age and
    was reaped at once, without the 14-day wait a dirty worktree is promised.
    Unlinking a file updates its directory's mtime, and that is the evidence."""
    repo = reaper_repo.repo
    deep = Path("deep") / "x" / "y" / "f.txt"
    (repo / deep).parent.mkdir(parents=True)
    (repo / deep).write_text("tracked\n")
    _git(repo, "add", str(deep))
    _git(repo, "commit", "-qm", "deep file")
    wt = tmp_path / "wt_deep"
    _git(repo, "worktree", "add", "-q", "-b", "deep-br", str(wt), "main")
    _age_path(wt, 20)
    (wt / deep).unlink()
    assert wl._has_uncommitted_changes(str(wt)), "precondition: git sees the deletion"

    # A worktree that reads as fresh returns before the dirty check, so the age
    # and the action are what this asserts.
    cls = wl._classify(_wt_by_path(repo, wt), wl._list_worktrees(repo), repo, allow_network=False)
    assert cls["age_days"] < 1, cls
    assert cls["action"] == "none", cls


def test_deleting_a_quoted_deep_path_counts_as_recent_activity(reaper_repo, tmp_path):
    """With the default `core.quotePath`, git C-quotes a path holding non-ASCII
    bytes (`"deep-\\377/x/y/f.txt"`), so the probe stat'ed an escaped name that
    does not exist and found no activity. The status is read with `-z`, which
    never quotes."""
    repo = reaper_repo.repo
    deep = Path(os.fsdecode(b"deep-\xff")) / "x" / "y" / "f.txt"
    (repo / deep).parent.mkdir(parents=True)
    (repo / deep).write_text("tracked\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "quoted deep file")
    wt = tmp_path / "wt_quoted"
    _git(repo, "worktree", "add", "-q", "-b", "quoted-br", str(wt), "main")
    _age_path(wt, 20)
    (wt / deep).unlink()
    assert wl._has_uncommitted_changes(str(wt)), "precondition: git sees the deletion"

    cls = wl._classify(_wt_by_path(repo, wt), wl._list_worktrees(repo), repo, allow_network=False)
    assert cls["age_days"] < 1, cls
    assert cls["action"] == "none", cls


def test_an_edit_inside_a_submodule_counts_as_recent_activity(reaper_repo, tmp_path):
    """A submodule's changes reach the parent's status only as ` M <gitlink>`,
    and the gitlink directory's own mtime does not move when a file deep inside
    it is edited. The probe reads the submodule's own status instead."""
    repo = reaper_repo.repo
    sub = tmp_path / "subsrc"
    sub.mkdir()
    _git(sub, "init", "-q", "-b", "main")
    _git(sub, "config", "user.email", "t@t")
    _git(sub, "config", "user.name", "t")
    (sub / "a" / "b").mkdir(parents=True)
    (sub / "a" / "b" / "s.txt").write_text("s\n")
    _git(sub, "add", "-A")
    _git(sub, "commit", "-qm", "s0")
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "mod")
    _git(repo, "commit", "-qm", "add submodule")
    wt = tmp_path / "wt_sub"
    _git(repo, "worktree", "add", "-q", "-b", "sub-br", str(wt), "main")
    _git(wt, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q")
    _age_path(wt, 20)
    # `_age_path` skips every `.git` entry, but the submodule's `.git` FILE sits
    # two levels down, where the shallow walk samples it; left fresh, it made
    # this worktree read as active whatever the probe did. Its git dir holds the
    # HEAD and reflog the probe now reads, written fresh by the checkout above.
    old = time.time() - 20 * 86400
    os.utime(wt / "mod" / ".git", (old, old))
    _age_git_dir(wt / "mod", 20)
    (wt / "mod" / "a" / "b" / "s.txt").write_text("edited inside the submodule\n")
    assert wl._has_uncommitted_changes(str(wt)), "precondition: the parent sees a dirty gitlink"

    cls = wl._classify(_wt_by_path(repo, wt), wl._list_worktrees(repo), repo, allow_network=False)
    assert cls["age_days"] < 1, cls
    assert cls["action"] == "none", cls


def test_a_rename_below_the_shallow_walk_counts_as_recent_activity(reaper_repo, tmp_path):
    """A renamed file keeps its old mtime, so the rename shows only in the
    directory that gained the new name. Its mtime is what counts it."""
    repo = reaper_repo.repo
    deep = Path("deep") / "x" / "y"
    (repo / deep).mkdir(parents=True)
    (repo / deep / "old.txt").write_text("tracked\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "rename source")
    wt = tmp_path / "wt_rename"
    _git(repo, "worktree", "add", "-q", "-b", "rename-br", str(wt), "main")
    _age_path(wt, 20)
    _git(wt, "mv", str(deep / "old.txt"), str(deep / "new.txt"))

    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 < 1


def test_an_edit_after_classification_holds_an_unmerged_worktree(reaper_repo, tmp_path, monkeypatch):
    """The scan classifies every worktree first and archives afterwards, and the
    merge verdict can wait on the network for up to 30 seconds, so a worktree
    can be edited after its age was read. The archive step re-reads the age in
    both lanes, as it re-reads processes, locks and nesting.

    The late edit goes to a file that is ALREADY modified, so HEAD and the
    status output are unchanged and the fingerprint comparison cannot see it:
    only the age re-check can, which is what this test pins (with any other
    edit, removing the re-check left it green)."""
    repo = reaper_repo.repo
    wt = reaper_repo.wt_det_unmerged
    (wt / "a.txt").write_text("modified before the scan\n")
    _age_path(wt, 20)
    before = wl._classify(_wt_by_path(repo, wt), wl._list_worktrees(repo), repo, allow_network=False)
    assert before["state"] == wl.STATE_REAP_UNMERGED, "precondition: due on the unmerged lane"

    real = wl._classify

    def classify_then_edit(entry, *args, **kwargs):
        out = real(entry, *args, **kwargs)
        if Path(entry["path"]) == wt:
            (wt / "a.txt").write_text("edited again after classification\n")
        return out

    monkeypatch.setattr(wl, "_classify", classify_then_edit)
    assert _run_main(monkeypatch, repo, tmp_path / "trash", argv=("worktree_lifecycle.py", "--no-network")) == 0
    assert wt.exists(), "a worktree edited after it was classified was archived"
    assert (wt / "a.txt").read_text() == "edited again after classification\n"


def test_probing_a_nested_repository_does_not_make_it_look_active(reaper_repo, tmp_path):
    """Reading a nested repository's own status must not move its `.git`
    directory's mtime, which the shallow walk reads at depth two. With git's
    optional locks on, `git status` took `index.lock` there, so the reaper's
    first probe made an idle worktree read as active on every later run."""
    repo = reaper_repo.repo
    wt = tmp_path / "wt_nested"
    _git(repo, "worktree", "add", "-q", "-b", "nested-br", str(wt), "main")
    nested = wt / "nested"
    nested.mkdir()
    _git(nested, "init", "-q")
    _git(nested, "config", "user.email", "t@t")
    _git(nested, "config", "user.name", "t")
    (nested / "f.txt").write_text("f\n")
    _git(nested, "add", "-A")
    _git(nested, "commit", "-qm", "nested")
    _age_path(wt, 20)
    old = time.time() - 20 * 86400
    for p in [nested / ".git", *(nested / ".git").rglob("*")]:  # `_age_path` skips `.git`
        os.utime(p, (old, old), follow_symlinks=False)

    ages = [(time.time() - wl._last_activity_time(str(wt))) / 86400 for _ in range(3)]
    assert min(ages) > 19, ages


def test_an_old_file_moved_into_a_deep_directory_counts_as_recent_activity(reaper_repo, tmp_path):
    """Moving a file keeps its old mtime, so an untracked file moved into a
    directory below the shallow walk shows only in that directory's mtime."""
    repo = reaper_repo.repo
    deep = Path("deep") / "x" / "y"
    (repo / deep).mkdir(parents=True)
    (repo / deep / "tracked.txt").write_text("tracked\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "deep directory")
    wt = tmp_path / "wt_moved"
    _git(repo, "worktree", "add", "-q", "-b", "moved-br", str(wt), "main")
    outside = tmp_path / "moved.txt"
    outside.write_text("written long ago\n")
    _age_path(wt, 20)
    old = time.time() - 20 * 86400
    os.utime(outside, (old, old))
    outside.rename(wt / deep / "moved.txt")

    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 < 1


def test_an_unreadable_age_at_archive_time_skips_rather_than_raises(reaper_repo, tmp_path, monkeypatch):
    """The archive-time age re-check runs outside the classification's error
    handling, so a worktree removed in between must be skipped, not end the run."""
    repo = reaper_repo.repo
    wt = reaper_repo.wt_det_unmerged
    _age_path(wt, 20)

    def gone(_path, **_kwargs):
        raise FileNotFoundError("removed during the scan")

    monkeypatch.setattr(wl, "_last_activity_time", gone)
    monkeypatch.setattr(wl, "TRASH_DIR", tmp_path / "trash")
    monkeypatch.setattr(wl, "LOG_DIR", tmp_path / "trash" / "logs")
    entry = _wt_by_path(repo, wt)
    assert wl._trash_worktree(entry, repo, lane="unmerged", min_idle_days=14) is False
    assert wt.exists()


def test_a_failed_status_at_archive_time_holds_the_worktree(reaper_repo, tmp_path, monkeypatch, capsys):
    """The archive-time re-check is the only guard against an edit made after
    classification. A git status that cannot answer there must hold the
    worktree, not fall back to the shallow walk and read as idle. Classification
    keeps the fallback."""
    repo = reaper_repo.repo
    wt = reaper_repo.wt_det_unmerged
    _age_path(wt, 20)
    real = wl._run_git_bytes

    def status_fails(root, args, *, timeout):
        return None if args[:1] == ["status"] else real(root, args, timeout=timeout)

    monkeypatch.setattr(wl, "_run_git_bytes", status_fails)
    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 > 19, "classification degrades to the walk"
    monkeypatch.setattr(wl, "TRASH_DIR", tmp_path / "trash")
    monkeypatch.setattr(wl, "LOG_DIR", tmp_path / "trash" / "logs")
    assert wl._trash_worktree(_wt_by_path(repo, wt), repo, lane="unmerged", min_idle_days=14) is False
    assert "cannot re-read its activity time" in capsys.readouterr().out
    assert wt.exists()


def test_a_spent_nested_probe_budget_holds_rather_than_reads_idle(reaper_repo, tmp_path, monkeypatch):
    """Nested probes share one time budget per scan. Once it is spent the
    classification stops descending, and the strict archive-time probe raises
    rather than reporting the nested repository as idle. `main` resets it."""
    repo = reaper_repo.repo
    wt = _add_submodule_worktree(repo, tmp_path, "wt_budget")
    _age_submodule_worktree(wt, 20)
    (wt / "mod" / "a" / "b" / "s.txt").write_text("edited inside the submodule\n")

    roots = []
    for name in ("_run_git", "_run_git_bytes"):
        real = getattr(wl, name)

        def recording(root, args, *, timeout, _real=real):
            roots.append(Path(root))
            return _real(root, args, timeout=timeout)

        monkeypatch.setattr(wl, name, recording)
    monkeypatch.setattr(wl, "_nested_probe_deadline", time.monotonic() - 1)
    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 > 19, "no descent once spent"
    with pytest.raises(wl._ProbeFailed):
        wl._last_activity_time(str(wt), strict=True)
    assert wt / "mod" not in roots, "a spent budget must start no nested git process at all"

    calls = []
    monkeypatch.setattr(wl, "_reset_nested_probe_budget", lambda: calls.append(1))
    assert _run_main(monkeypatch, repo, tmp_path / "trash", argv=("worktree_lifecycle.py", "--dry-run", "--no-network")) == 0
    assert calls == [1], "main must start each scan with a fresh budget"


def test_a_carriage_return_in_a_deep_path_is_read_as_bytes(reaper_repo, tmp_path):
    """Text mode translates a carriage return inside a NUL-delimited path, so
    the parsed name was not the file on disk and a deep EDIT went unseen. An
    edit, because only the status reading can see one: a deletion is now also
    dated by the directory walk, so it could not tell the parse was wrong."""
    repo = reaper_repo.repo
    deep = Path("deep\rcr") / "x" / "y" / "f.txt"
    (repo / deep).parent.mkdir(parents=True)
    (repo / deep).write_text("tracked\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "carriage return in a path")
    wt = tmp_path / "wt_cr"
    _git(repo, "worktree", "add", "-q", "-b", "cr-br", str(wt), "main")
    _age_path(wt, 20)
    (wt / deep).write_text("edited\n")

    assert (time.time() - wl._git_activity_time(str(wt))) / 86400 < 1


def test_a_clean_checkout_inside_a_submodule_counts_as_recent_activity(reaper_repo, tmp_path):
    """Checking out another revision inside a submodule leaves its status clean,
    and the parent shows only ` M mod`. The submodule's HEAD and reflog record
    when HEAD moved there."""
    repo = reaper_repo.repo
    wt = _add_submodule_worktree(repo, tmp_path, "wt_subhead")
    _age_submodule_worktree(wt, 20)
    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 > 19, "precondition: reads idle"
    _git(wt / "mod", "checkout", "-q", "HEAD~1")
    assert not _git(wt / "mod", "status", "--porcelain"), "precondition: the submodule is clean"

    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 < 1


def test_a_dirty_check_that_cannot_answer_counts_as_dirty(reaper_repo, monkeypatch):
    """FAIL-CLOSED: when `git status` cannot answer, the worktree is treated as
    dirty, so an error holds it for the long window instead of archiving it
    early. The dirty check now decides the lane, so this is load-bearing."""
    repo = reaper_repo.repo
    wt = reaper_repo.wt_branch_merged
    _age_path(wt, 10)
    real = wl._run_git

    def failing_status(root, args, *, timeout):
        if args[:2] == ["status", "--porcelain"]:
            return None
        return real(root, args, timeout=timeout)

    monkeypatch.setattr(wl, "_run_git", failing_status)
    cls = wl._classify(_wt_by_path(repo, wt), wl._list_worktrees(repo), repo, allow_network=False)
    assert cls["dirty"] is True, cls
    assert cls["state"] == wl.STATE_AT_RISK, cls


def test_config_that_hides_untracked_files_cannot_make_a_worktree_read_clean(reaper_repo):
    """`status.showUntrackedFiles=no` drops every untracked file from a bare
    `git status`. The dirty check pins its flags, so an untracked file still
    counts and the worktree stays off the short clock."""
    repo = reaper_repo.repo
    _git(repo, "config", "status.showUntrackedFiles", "no")
    wt = reaper_repo.wt_branch_merged
    (wt / "new.txt").write_text("untracked work\n")
    _age_path(wt, 10)
    cls = wl._classify(_wt_by_path(repo, wt), wl._list_worktrees(repo), repo, allow_network=False)
    assert cls["dirty"] is True, cls
    assert cls["state"] == wl.STATE_AT_RISK, cls


def test_a_worktree_dirtied_after_classification_is_not_archived_on_the_merged_clock(
    reaper_repo,
    tmp_path,
    monkeypatch,
):
    """The scan takes minutes, so the archive step re-reads dirtiness for the
    merged lane, as it already re-reads processes, locks and nesting."""
    repo = reaper_repo.repo
    wt = reaper_repo.wt_branch_merged
    _age_path(wt, 10)
    cls = wl._classify(_wt_by_path(repo, wt), wl._list_worktrees(repo), repo, allow_network=False)
    assert cls["state"] == wl.STATE_REAP_MERGED, cls  # clean when classified
    (wt / "late.txt").write_text("written during the scan\n")
    monkeypatch.setattr(wl, "TRASH_DIR", tmp_path / "trash")
    monkeypatch.setattr(wl, "LOG_DIR", tmp_path / "trash" / "logs")
    assert wl._trash_worktree(_wt_by_path(repo, wt), repo, lane="merged") is False
    assert wt.exists() and (wt / "late.txt").is_file()


def test_the_real_script_survives_a_worktree_name_that_is_not_utf8(tmp_path):
    """Run the script the way the timer does: as a process whose stdout is a
    pipe, which Python opens with strict error handling. A worktree name that is
    not UTF-8 reaches every log line naming it, and the first such line used to
    raise and end the run. pytest's captured stdout does not raise, so this is
    the only test that sees the printing half of the failure.
    """
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "core.quotePath", "false")
    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "c0")
    # The script resolves its repository from its own location.
    (repo / "scripts" / "worktree_lifecycle.py").write_bytes(_SCRIPT.read_bytes())
    wt = Path(os.fsdecode(os.fsencode(str(tmp_path)) + b"/wt-\xff"))
    _git(repo, "worktree", "add", "-q", "--detach", str(wt), "main")
    _age_path(wt, 20)

    # Strict UTF-8 stdio, which is what the timer gets under a UTF-8 locale.
    # Pinned rather than inherited: a C locale or Python's UTF-8 mode makes the
    # streams tolerant, and the printing half of this test would pass vacuously.
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "LC_ALL")}
    env.update(HOME=str(tmp_path / "home"), LANG="en_US.UTF-8", PYTHONIOENCODING="utf-8:strict")
    proc = subprocess.run(
        [sys.executable, str(repo / "scripts" / "worktree_lifecycle.py"), "--no-network"],
        cwd=repo,
        capture_output=True,
        text=True,
        errors="replace",
        env=env,
        timeout=300,  # below the 600 s per-test timeout, so this fires first
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "TRASH" in proc.stdout, proc.stdout[-2000:]
    assert not wt.exists(), "the clean merged worktree should have been archived"
# ─── activity clock v3: one signal per kind of change ────────────────────────


def _untracked_deep_worktree(repo: Path, tmp_path: Path, name: str) -> Path:
    wt = tmp_path / name
    _git(repo, "worktree", "add", "-q", "-b", f"{name}-br", str(wt), "main")
    return wt


def test_renaming_an_untracked_folder_deep_in_the_tree_counts_as_recent_activity(
    reaper_repo, tmp_path
):
    """A renamed folder keeps its own mtime and git reports only the new paths,
    whose files are old: only the directory that HOLDS the folder moves, and the
    first-existing-ancestor reading stopped at the renamed folder itself.
    MEASURED before the tree walk: 20.0 days after today's rename."""
    wt = _untracked_deep_worktree(reaper_repo.repo, tmp_path, "wt_dir_rename")
    old = wt / "x" / "y" / "z" / "oldfolder"
    old.mkdir(parents=True)
    (old / "file.txt").write_text("untracked\n")
    _age_path(wt, 20)
    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 > 19, (
        "control: idle before the rename"
    )
    old.rename(old.parent / "newfolder")
    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 < 1


def test_deleting_the_last_untracked_file_in_a_deep_folder_counts_as_recent_activity(
    reaper_repo, tmp_path
):
    """Git reports nothing at all afterwards -- the file is gone and an empty
    folder is not listed -- so no status-based reading can see it. Its folder's
    mtime is the only evidence (MEASURED before the tree walk: 20.0 days)."""
    wt = _untracked_deep_worktree(reaper_repo.repo, tmp_path, "wt_last_untracked")
    deep = wt / "x" / "y" / "z"
    deep.mkdir(parents=True)
    (deep / "only.txt").write_text("untracked\n")
    _age_path(wt, 20)
    (deep / "only.txt").unlink()
    assert _git(wt, "status", "--porcelain", "-uall") == "", "precondition: git sees nothing"
    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 < 1


def test_a_commit_in_the_worktree_counts_as_recent_activity(reaper_repo, tmp_path):
    """A deep edit, then committed: the status is clean again and the walk's top
    two levels never held the file. Only HEAD's move says the worktree was used
    (MEASURED before: 20.0 days after the commit)."""
    repo = reaper_repo.repo
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "src" / "pkg" / "mod.py").write_text("v1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "deep file")
    wt = _untracked_deep_worktree(repo, tmp_path, "wt_commit")
    _git(wt, "config", "user.email", "t@t")
    _git(wt, "config", "user.name", "t")
    _age_path(wt, 20)
    (wt / "src" / "pkg" / "mod.py").write_text("v2\n")
    os.utime(
        wt / "src" / "pkg", (time.time() - 20 * 86400,) * 2
    )  # an in-place edit, and only an edit
    _git(wt, "commit", "-qam", "edit deep")
    assert _git(wt, "status", "--porcelain") == "", "precondition: clean after the commit"
    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 < 1


def test_git_gc_does_not_make_an_idle_worktree_look_active(reaper_repo, tmp_path):
    """`git gc` rewrites every worktree's reflog FILE (and the directory holding
    it), so a clock reading those mtimes would see every worktree as just used
    after any gc. The entries' own timestamps survive (MEASURED), and are what
    is read."""
    repo = reaper_repo.repo
    wt = _untracked_deep_worktree(repo, tmp_path, "wt_gc")
    _git(wt, "config", "user.email", "t@t")
    _git(wt, "config", "user.name", "t")
    (wt / "f.txt").write_text("x\n")
    _git(wt, "add", "f.txt")
    _git(wt, "commit", "-qm", "a real move of HEAD")
    _age_path(wt, 20)
    _git(repo, "gc", "-q")
    _git(repo, "reflog", "expire", "--all")
    log = Path(_git(wt, "rev-parse", "--absolute-git-dir").strip()) / "logs" / "HEAD"
    assert (time.time() - log.stat().st_mtime) / 86400 < 1, "precondition: gc rewrote the file"
    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 > 19


def test_creating_a_worktree_on_a_branch_is_not_read_as_a_move_of_head(reaper_repo, tmp_path):
    """Creation on a branch writes an all-zeros entry AND a `reset: moving to
    HEAD` with the same commit on both sides (MEASURED). Neither is use."""
    wt = _untracked_deep_worktree(reaper_repo.repo, tmp_path, "wt_created")
    log = Path(_git(wt, "rev-parse", "--absolute-git-dir").strip()) / "logs" / "HEAD"
    assert len(log.read_text().splitlines()) == 2, "precondition: both creation entries are there"
    assert wl._head_moved_time(log, strict=True) == 0.0


def test_a_commit_in_a_nested_repo_with_reflogs_off_counts_as_recent_activity(
    reaper_repo, tmp_path
):
    """With ``core.logAllRefUpdates=false`` a commit on a branch writes no HEAD
    reflog entry and leaves HEAD itself alone, and the nested status is clean
    after it. The commit rewrites the nested repository's index, so its git
    directory's mtime moves -- below the top two levels, nothing else sees it."""
    wt = _untracked_deep_worktree(reaper_repo.repo, tmp_path, "wt_nested_nolog")
    nested = wt / "x" / "y" / "clone"
    nested.mkdir(parents=True)
    _git(nested, "init", "-q", "-b", "main")
    _git(nested, "config", "core.logAllRefUpdates", "false")
    _git(nested, "config", "user.email", "t@t")
    _git(nested, "config", "user.name", "t")
    (nested / "f").write_text("1\n")
    _git(nested, "add", "f")
    _git(nested, "commit", "-qm", "c1")
    assert not (nested / ".git" / "logs" / "HEAD").exists(), "precondition: no HEAD reflog"
    _age_path(wt, 20)
    _age_git_dir(nested, 20)
    (nested / "f").write_text("2\n")
    os.utime(nested, (time.time() - 20 * 86400,) * 2)
    _git(nested, "commit", "-qam", "c2")
    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 < 1


def test_an_unreadable_folder_holds_at_archive_time(reaper_repo, tmp_path):
    """A folder that exists but cannot be listed is not evidence of idleness.
    Classification reads around it; the strict archive-time probe raises."""
    if os.geteuid() == 0:
        pytest.skip("root reads a mode-000 folder")
    wt = _untracked_deep_worktree(reaper_repo.repo, tmp_path, "wt_unreadable")
    locked = wt / "x" / "sealed"
    locked.mkdir(parents=True)
    (locked / "f.txt").write_text("untracked\n")
    _age_path(wt, 20)
    locked.chmod(0)
    try:
        assert (time.time() - wl._last_activity_time(str(wt))) / 86400 > 19, (
            "classification reads around it"
        )
        with pytest.raises(wl._ProbeFailed):
            wl._last_activity_time(str(wt), strict=True)
    finally:
        locked.chmod(0o755)


def test_nested_probe_timeouts_never_run_past_the_deadline(reaper_repo, tmp_path, monkeypatch):
    """One deadline, and every nested git call's timeout is recomputed from it,
    so no call can run past it and nothing is charged twice."""
    wt = _add_submodule_worktree(reaper_repo.repo, tmp_path, "wt_deadline")
    _age_submodule_worktree(wt, 20)
    (wt / "mod" / "a" / "b" / "s.txt").write_text("edited inside the submodule\n")
    calls = []
    for name in ("_run_git", "_run_git_bytes"):
        real = getattr(wl, name)

        def recording(root, args, *, timeout, _real=real):
            calls.append((Path(root), timeout, time.monotonic()))
            out = _real(root, args, timeout=timeout)
            if Path(root) == wt / "mod":
                time.sleep(0.3)  # so a timeout computed once and reused shows
            return out

        monkeypatch.setattr(wl, name, recording)
    deadline = time.monotonic() + 2.0
    monkeypatch.setattr(wl, "_nested_probe_deadline", deadline)
    wl._last_activity_time(str(wt))
    nested = [(t, at) for root, t, at in calls if root == wt / "mod"]
    assert len(nested) == 2, f"precondition: two nested calls, got {nested}"
    for timeout, at in nested:
        assert timeout <= deadline - at + 0.05, (timeout, deadline - at)


def test_a_change_after_classification_holds_even_when_no_signal_sees_it(
    reaper_repo, tmp_path, monkeypatch, capsys
):
    """The fingerprint is the backstop that does not rest on the activity
    signals being complete: any change in HEAD or the status between the scan
    and the archive holds the worktree."""
    repo = reaper_repo.repo
    wt = _untracked_deep_worktree(repo, tmp_path, "wt_fp")
    _age_path(wt, 20)
    row = wl._classify(_wt_by_path(repo, wt), wl._list_worktrees(repo), repo, allow_network=False)
    assert row["action"] == "trash" and row["fingerprint"], row
    (wt / "new-untracked.txt").write_text("made after the scan\n")
    frozen = time.time() - 20 * 86400
    monkeypatch.setattr(
        wl, "_last_activity_time", lambda _p, **_k: frozen
    )  # a clock that misses it
    monkeypatch.setattr(wl, "TRASH_DIR", tmp_path / "trash")
    monkeypatch.setattr(wl, "LOG_DIR", tmp_path / "trash" / "logs")
    assert wl._trash_worktree(row, repo, lane="unmerged", min_idle_days=14) is False
    assert "git state changed between classification and reap" in capsys.readouterr().out
    assert wt.exists()


def test_a_held_worktree_stops_advertising_its_archive(reaper_repo, tmp_path, monkeypatch):
    """The board was published before archiving with `action: trash`; a worktree
    the archive step held kept that row for a day. Its row now says why it was
    held, and no longer says it will be archived."""
    import json

    cache = tmp_path / "board.json"
    monkeypatch.setattr(wl, "BOARD_CACHE", cache)
    target = reaper_repo.wt_branch_merged
    real = wl._is_locked_now
    monkeypatch.setattr(wl, "_is_locked_now", lambda p: Path(p) == target or real(p))
    _run_main(monkeypatch, reaper_repo.repo, tmp_path / "trash")
    assert target.exists()
    row = next(r for r in json.loads(cache.read_text())["worktrees"] if Path(r["path"]) == target)
    assert row["action"] == "none", row
    assert "archive held this run: locked between classification and reap" in row["reason"], row
def test_switching_to_a_new_branch_on_the_same_commit_counts_as_recent_activity(
    reaper_repo, tmp_path
):
    """`git switch -c` to start new work in an old worktree changes no file and
    no commit; the reflog entry is the only trace. Only creation's own entries
    are skipped, so this one counts."""
    wt = _untracked_deep_worktree(reaper_repo.repo, tmp_path, "wt_switch")
    _age_path(wt, 20)
    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 > 19, (
        "control: idle before the switch"
    )
    _git(wt, "switch", "-q", "-c", "new-work")
    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 < 1


def test_a_missing_classification_fingerprint_holds(reaper_repo, tmp_path, monkeypatch, capsys):
    """A row `_classify` produced always carries the key. When git could not
    answer at classification there is nothing to compare against, and the
    archive step holds rather than skipping the comparison."""
    repo = reaper_repo.repo
    wt = _untracked_deep_worktree(repo, tmp_path, "wt_fp_none")
    _age_path(wt, 20)
    row = wl._classify(_wt_by_path(repo, wt), wl._list_worktrees(repo), repo, allow_network=False)
    row["fingerprint"] = None
    monkeypatch.setattr(wl, "TRASH_DIR", tmp_path / "trash")
    monkeypatch.setattr(wl, "LOG_DIR", tmp_path / "trash" / "logs")
    assert wl._trash_worktree(row, repo, lane="unmerged", min_idle_days=14) is False
    assert "could not be read at classification" in capsys.readouterr().out
    assert wt.exists()
def test_a_branch_switch_after_classification_holds(reaper_repo, tmp_path, monkeypatch, capsys):
    """The fingerprint carries the branch name, so a `git switch -c` between
    the scan and the archive holds the worktree even with a clock that missed
    it (the commit and the status are both unchanged)."""
    repo = reaper_repo.repo
    wt = _untracked_deep_worktree(repo, tmp_path, "wt_fp_switch")
    _age_path(wt, 20)
    row = wl._classify(_wt_by_path(repo, wt), wl._list_worktrees(repo), repo, allow_network=False)
    assert row["action"] == "trash" and row["fingerprint"], row
    _git(wt, "switch", "-q", "-c", "started-after-the-scan")
    frozen = time.time() - 20 * 86400
    monkeypatch.setattr(wl, "_last_activity_time", lambda _p, **_k: frozen)
    monkeypatch.setattr(wl, "TRASH_DIR", tmp_path / "trash")
    monkeypatch.setattr(wl, "LOG_DIR", tmp_path / "trash" / "logs")
    assert wl._trash_worktree(row, repo, lane="unmerged", min_idle_days=14) is False
    assert "git state changed between classification and reap" in capsys.readouterr().out
    assert wt.exists()
# ─── round 3: robustness of the three signals ────────────────────────────────


def test_a_nested_repo_whose_path_holds_a_newline_is_still_read(reaper_repo, tmp_path):
    """Line-based parsing of git's paths split such a path in two, and the
    strict archive-time probe then held the worktree on every run. One path,
    read as bytes, with only git's own terminating newline removed."""
    wt = _untracked_deep_worktree(reaper_repo.repo, tmp_path, "wt_newline_nested")
    nested = wt / "x" / "odd\nname"
    nested.mkdir(parents=True)
    _git(nested, "init", "-q", "-b", "main")
    _git(nested, "config", "user.email", "t@t")
    _git(nested, "config", "user.name", "t")
    (nested / "f").write_text("1\n")
    _git(nested, "add", "f")
    _git(nested, "commit", "-qm", "c1")
    _age_path(wt, 20)
    _age_git_dir(nested, 20)
    _age_reflog(nested, 20)
    assert (time.time() - wl._last_activity_time(str(wt), strict=True)) / 86400 > 19, "control: idle"
    # A commit that changes no file: only that repository's history and index
    # show it, so it is seen only if the RIGHT git directory was read.
    _git(nested, "commit", "-q", "--allow-empty", "-m", "c2")
    assert (time.time() - wl._last_activity_time(str(wt), strict=True)) / 86400 < 1


def test_a_reflog_entry_larger_than_the_tail_read_is_still_seen(reaper_repo, tmp_path):
    """A commit message has no size bound, so the newest entry can outgrow the
    fixed tail read; the cut fragment was dropped and the commit went unseen.
    The read now extends backward until it finds a whole counted entry."""
    wt = _untracked_deep_worktree(reaper_repo.repo, tmp_path, "wt_huge_reflog")
    _git(wt, "config", "user.email", "t@t")
    _git(wt, "config", "user.name", "t")
    _age_path(wt, 20)
    msg = tmp_path / "msg.txt"
    msg.write_text("x" * (wl._REFLOG_TAIL_BYTES + 5000) + "\n")
    _git(wt, "commit", "-q", "--allow-empty", "-F", str(msg))
    log = Path(_git(wt, "rev-parse", "--absolute-git-dir").strip()) / "logs" / "HEAD"
    assert log.stat().st_size > wl._REFLOG_TAIL_BYTES, (
        "precondition: the newest entry outgrows the tail"
    )
    assert (time.time() - wl._head_moved_time(log, strict=True)) / 86400 < 1


def test_a_commit_between_the_fingerprints_two_reads_is_not_missed(
    reaper_repo, tmp_path, monkeypatch
):
    """HEAD and the status are separate git calls. A commit landing between
    them paired the old HEAD with the new, clean status, which can equal the
    classification digest. HEAD is read again after the status, and a change
    in between reads as no answer, which holds."""
    wt = _untracked_deep_worktree(reaper_repo.repo, tmp_path, "wt_torn")
    _git(wt, "config", "user.email", "t@t")
    _git(wt, "config", "user.name", "t")
    real = wl._run_git_bytes

    def commit_after_status(root, args, *, timeout):
        out = real(root, args, timeout=timeout)
        if args[:1] == ["status"]:
            _git(wt, "commit", "-q", "--allow-empty", "-m", "lands between the reads")
        return out

    monkeypatch.setattr(wl, "_run_git_bytes", commit_after_status)
    assert wl._state_fingerprint(str(wt)) is None


def test_maintenance_in_a_nested_repo_does_not_keep_the_worktree_active(reaper_repo, tmp_path):
    """`git gc` and `git maintenance` in a nested repository move its git
    directory's mtime (MEASURED) without anyone using it, so reading that
    directory kept a stale worktree looking used for as long as maintenance
    ran. The index file is read instead; gc leaves it alone."""
    wt = _untracked_deep_worktree(reaper_repo.repo, tmp_path, "wt_nested_gc")
    nested = wt / "x" / "y" / "clone"
    nested.mkdir(parents=True)
    _git(nested, "init", "-q", "-b", "main")
    _git(nested, "config", "user.email", "t@t")
    _git(nested, "config", "user.name", "t")
    for i in range(3):
        (nested / f"f{i}").write_text(f"{i}\n")
        _git(nested, "add", "-A")
        _git(nested, "commit", "-qm", f"c{i}")
    _age_path(wt, 20)
    _age_git_dir(nested, 20)
    _age_reflog(nested, 20)
    _git(nested, "gc", "-q")
    assert (time.time() - (nested / ".git").stat().st_mtime) / 86400 < 1, (
        "precondition: gc moved the git dir"
    )
    assert (time.time() - wl._last_activity_time(str(wt))) / 86400 > 19



def test_a_non_utf8_name_with_quotepath_off_does_not_crash_the_dirty_check(tmp_path):
    """`core.quotePath=false` prints the name raw, and a strict decode raised out of
    the dirty check the lane rule depends on."""
    repo = tmp_path / "qp"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _git(repo, "config", "core.quotePath", "false")
    (repo / os.fsdecode(b"bad-\xff.txt")).write_text("x\n")
    assert wl._has_uncommitted_changes(str(repo)) is True


# ─── recovery reattaches to the preserved registration ───────────────────────


def _drop_registration(repo: Path, wt: Path) -> None:
    """Remove an archived worktree's registration, as an old archive or a repo-wide
    prune would have. Recovery then cannot reattach and must recreate."""
    _git(repo, "worktree", "unlock", str(wt))
    _git(repo, "worktree", "prune")


def _trash_dirty(reaper_repo, tmp_path, monkeypatch, edit: str = "DIRTY EDIT\n") -> Path:
    """Archive `wt_branch_merged` holding an uncommitted edit to tracked `a.txt`."""
    trash = tmp_path / "trash"
    trash.mkdir(exist_ok=True)
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    wt = reaper_repo.wt_branch_merged
    (wt / "a.txt").write_text(edit)
    assert wl._trash_worktree(_wt_by_path(reaper_repo.repo, wt), reaper_repo.repo, lane="unmerged") is True
    assert not wt.exists()
    return wt


def _disable_compression(monkeypatch) -> None:
    def _no_tar(*_a, **_k):
        raise OSError("compression disabled for this test")

    monkeypatch.setattr(wl.tarfile, "open", _no_tar)


def _only_entry(tmp_path: Path) -> Path:
    (entry,) = [
        d
        for d in (tmp_path / "trash").iterdir()
        if d.is_dir() and d.name.startswith("wt_branch_merged")
    ]
    return entry


def _state(wt: Path) -> tuple[str, str, str]:
    """Everything a recovery must preserve: index entries with flags, status, content."""
    return (
        _git(wt, "ls-files", "-s", "-v", "-t"),
        _git(wt, "status", "--porcelain=v2", "--untracked-files=all"),
        "".join(
            sorted(
                f"{p.relative_to(wt)}={p.read_bytes()!r}\n"
                for p in wt.rglob("*")
                if p.is_file() and ".git" not in p.parts
            )
        ),
    )


def _rich_dirty_state(wt: Path) -> None:
    (wt / "a.txt").write_text("STAGED UNIQUE\n")
    _git(wt, "add", "a.txt")
    (wt / "a.txt").write_text("WORKTREE UNIQUE\n")
    (wt / "ita.txt").write_text("intent to add\n")
    _git(wt, "add", "-N", "ita.txt")
    (wt / "untracked.txt").write_text("untracked\n")


def test_recover_leaves_the_reapers_patch_file_and_names_it(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
):
    """The reaper writes its `.dirty.patch` snapshot INTO the tree before archiving,
    so a reattach brings it back as an untracked file. It is left where it is —
    nothing is deleted on a guess — and the recovery names it as the reaper's
    snapshot, safe to delete once checked."""
    wt = _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    capsys.readouterr()
    report: dict = {}
    assert wl._recover("wt_branch_merged", reaper_repo.repo, report) is True
    assert report.get("mode") == "reattached", report
    assert (wt / "a.txt").read_text() == "DIRTY EDIT\n"
    assert (wt / ".dirty.patch").is_file(), "the reaper's snapshot must be left in place"
    out, err = capsys.readouterr()
    said = out + err
    assert str(wt / ".dirty.patch") in said, said
    assert "snapshot" in said and "safe to delete" in said, said
    assert not report.get("incomplete"), report


@pytest.mark.parametrize("compress", [True, False], ids=["archive", "directory"])
def test_reattach_restores_the_exact_state(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
    compress,
):
    """The registration (and its index) survives archiving, so moving the tree back
    under it restores what no patch can carry: the staged/unstaged split, an
    intent-to-add entry, untracked files — byte for byte, flags included. The one
    addition is the reaper's own snapshot file, which is named, not removed."""
    wt = reaper_repo.wt_branch_merged
    _rich_dirty_state(wt)
    before = _state(wt)
    if not compress:
        _disable_compression(monkeypatch)
    trash = tmp_path / "trash"
    trash.mkdir(exist_ok=True)
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    assert wl._trash_worktree(_wt_by_path(reaper_repo.repo, wt), reaper_repo.repo, lane="unmerged") is True
    capsys.readouterr()
    report: dict = {}
    assert wl._recover("wt_branch_merged", reaper_repo.repo, report) is True
    assert report.get("mode") == "reattached", report
    patch = wt / ".dirty.patch"
    assert patch.is_file()
    assert str(patch) in "".join(capsys.readouterr())
    patch.unlink()  # the only difference, and it was named
    assert _state(wt) == before


def test_reattach_keeps_the_worktrees_own_files_and_names_only_the_reapers(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
):
    """A worktree that already had a `.dirty.patch` of its own gets the reaper's
    snapshot under the next free name. Both survive, the worktree's own content is
    untouched, and its own `.trash_meta.json` gets its name back."""
    wt = reaper_repo.wt_branch_merged
    (wt / ".dirty.patch").write_text("MY OWN PATCH\n")
    (wt / ".trash_meta.json").write_text("MY OWN META\n")
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    capsys.readouterr()
    report: dict = {}
    assert wl._recover("wt_branch_merged", reaper_repo.repo, report) is True
    assert report.get("mode") == "reattached"
    assert (wt / ".dirty.patch").read_text() == "MY OWN PATCH\n"
    assert (wt / ".trash_meta.json").read_text() == "MY OWN META\n"
    left = sorted(p.name for p in wt.iterdir() if p.name.startswith(".dirty"))
    assert left == [".dirty.patch", ".dirty.patch.archived-1"], left
    assert (wt / "a.txt").read_text() == "DIRTY EDIT\n"
    said = "".join(capsys.readouterr())
    assert str(wt / ".dirty.patch.archived-1") in said, said


def test_reattach_after_the_branch_was_deleted_names_it_and_changes_nothing(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
):
    """A deleted branch is REPORTED, not repaired: HEAD keeps naming it, the index
    and files come back as archived, the run is incomplete, and the printed command
    recreates the branch at the recorded commit when a reader runs it.

    Recovery used to detach HEAD by itself, and on a git that merely failed to
    answer it detached a branch that still existed."""
    wt = reaper_repo.wt_branch_merged
    (wt / "a.txt").write_text("STAGED\n")
    _git(wt, "add", "a.txt")
    _trash_dirty(reaper_repo, tmp_path, monkeypatch, edit="WORKTREE\n")
    commit = reaper_repo.c0
    _git(reaper_repo.repo, "update-ref", "-d", "refs/heads/merged-br")
    capsys.readouterr()
    report: dict = {}
    assert wl._recover("wt_branch_merged", reaper_repo.repo, report) is True
    assert report.get("incomplete") is True, report
    out, err = capsys.readouterr()
    assert "no longer exists" in err and "Checked:" not in out, (out, err)
    assert subprocess.run(
        ["git", "-C", str(reaper_repo.repo), "rev-parse", "--verify", "-q",
         "refs/heads/merged-br"], capture_output=True,
    ).returncode == 1, "recovery must not recreate the branch itself"
    assert _git(wt, "symbolic-ref", "HEAD").strip() == "refs/heads/merged-br"
    assert _git(wt, "show", ":a.txt") == "STAGED\n"
    assert (wt / "a.txt").read_text() == "WORKTREE\n"

    # The command is printed on its own line, as it should be pasted: nothing
    # (not even a full stop) is glued to it.
    recipe = next(ln for ln in err.splitlines() if ln.startswith("    git -C"))
    cmd = shlex.split(recipe)
    assert cmd[:3] == ["git", "-C", str(wt)] and cmd[3:] == ["branch", "merged-br", commit]
    subprocess.run(cmd, check=True, capture_output=True)
    assert _git(wt, "rev-parse", "HEAD").strip() == commit
    assert _git(wt, "show", ":a.txt") == "STAGED\n", "the recipe must not touch the index"
    assert (wt / "a.txt").read_text() == "WORKTREE\n", "nor the files"


def test_a_cross_filesystem_reattach_never_deletes_the_complete_copy(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
):
    """Across filesystems a move is copy-then-delete-source. When the delete
    failed part way (a read-only directory), the source was left PARTIAL and the
    code deleted the COMPLETE copy at the destination. MEASURED: 10 of 40 files
    gone everywhere, and the entry's metadata with them."""
    _disable_compression(monkeypatch)
    wt = reaper_repo.wt_branch_merged
    for i in range(6):
        (wt / f"file{i}.txt").write_text(f"content {i}\n")
    ro = wt / "aa_ro"
    ro.mkdir()
    (ro / "inner.txt").write_text("inside a read-only directory\n")
    os.chmod(ro, 0o555)
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    entry = _only_entry(tmp_path)

    real_rename = os.rename

    def _exdev(src, dst, *a, **k):
        if Path(src) == entry:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_rename(src, dst, *a, **k)

    monkeypatch.setattr(wl.os, "rename", _exdev)
    report: dict = {}
    try:
        assert wl._recover("wt_branch_merged", reaper_repo.repo, report) is True
        assert report.get("mode") == "reattached", report
        for i in range(6):
            assert (wt / f"file{i}.txt").read_text() == f"content {i}\n"
        assert (wt / "aa_ro" / "inner.txt").read_text() == "inside a read-only directory\n"
        assert (wt / "a.txt").read_text() == "DIRTY EDIT\n"
    finally:
        monkeypatch.setattr(wl.os, "rename", real_rename)
        for p in (wt / "aa_ro", entry / "aa_ro"):
            if p.exists():
                os.chmod(p, 0o755)


def test_a_cross_filesystem_reattach_that_does_not_verify_keeps_the_archive(
    reaper_repo,
    tmp_path,
    monkeypatch,
):
    """The move-back half: with the source intact, only the copy is removed."""
    _disable_compression(monkeypatch)
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    entry = _only_entry(tmp_path)
    before = sorted(str(p.relative_to(entry)) for p in entry.rglob("*"))
    real_rename, real_git = os.rename, wl._run_git

    def _exdev(src, dst, *a, **k):
        if Path(src) == entry:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_rename(src, dst, *a, **k)

    def _silent(root, args, *, timeout):
        if "--absolute-git-dir" in args:
            return None
        return real_git(root, args, timeout=timeout)

    monkeypatch.setattr(wl.os, "rename", _exdev)
    monkeypatch.setattr(wl, "_run_git", _silent)
    assert wl._recover("wt_branch_merged", reaper_repo.repo, {}) is False
    monkeypatch.setattr(wl.os, "rename", real_rename)
    assert not reaper_repo.wt_branch_merged.exists(), "the unverified copy was left in place"
    assert sorted(str(p.relative_to(entry)) for p in entry.rglob("*")) == before
    assert _is_locked(reaper_repo.repo, reaper_repo.wt_branch_merged)


def test_an_older_archive_never_reattaches_under_a_newer_generation(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
):
    """Archive A1, recover it, archive the same path again as A2, then recover A1.
    The registration's `gitdir` points at the same path for both, so the path
    check accepted it: A1's tree came back under A2's index ("exactly as
    archived") and A2's history anchor was removed. MEASURED."""
    repo = reaper_repo.repo
    wt = reaper_repo.wt_branch_merged
    trash = tmp_path / "trash"
    _trash_dirty(reaper_repo, tmp_path, monkeypatch, edit="GENERATION ONE\n")
    (a1,) = trash.glob("wt_branch_merged*.tar.gz")
    assert wl._recover(a1.name, repo) is True
    (wt / "a.txt").write_text("GENERATION TWO\n")
    _git(wt, "add", "a.txt")
    assert wl._trash_worktree(_wt_by_path(repo, wt), repo, lane="unmerged") is True
    (a2,) = [p for p in trash.glob("wt_branch_merged*.tar.gz") if p != a1]

    report: dict = {}
    assert wl._recover(a1.name, repo, report) is False
    err = capsys.readouterr().err
    assert report.get("mode") != "reattached"
    assert not wt.exists(), "the older archive was placed at the path"
    assert _is_locked(repo, wt), "the newer archive's history anchor was removed"
    assert a2.name.removesuffix(".tar.gz") in err, err

    assert wl._recover(a2.name, repo, {}) is True
    assert _git(wt, "show", ":a.txt") == "GENERATION TWO\n"


def test_a_reattach_whose_commit_was_collected_is_incomplete(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
):
    """The lock anchors the registration, not a deleted branch's commit. Once the
    worktree's reflog expired, gc collected it and the reattach still said "exactly
    as archived" with exit 0 while `git status` showed no commits. MEASURED."""
    repo = reaper_repo.repo
    wt = reaper_repo.wt_branch_merged
    (wt / "own.txt").write_text("own\n")
    _git(wt, "add", "own.txt")
    _git(wt, "commit", "-q", "-m", "a commit only this branch has")
    unique = _git(wt, "rev-parse", "HEAD").strip()
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    _git(repo, "update-ref", "-d", "refs/heads/merged-br")
    _git(
        repo,
        "-c",
        "gc.reflogExpire=now",
        "-c",
        "gc.reflogExpireUnreachable=now",
        "gc",
        "-q",
        "--prune=now",
    )
    gone = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", unique], capture_output=True)
    assert gone.returncode != 0, "precondition: gc collected the branch's commit"

    report: dict = {}
    assert wl._recover("wt_branch_merged", repo, report) is True
    err = capsys.readouterr().err
    assert report.get("incomplete") is True
    assert unique[:8] in err and "no longer exists" in err.lower(), err


def test_a_non_utf8_untracked_name_does_not_crash_the_reattach(
    reaper_repo,
    tmp_path,
    monkeypatch,
):
    """The reattach verify decoded `git status` strictly. With core.quotePath off
    a raw name raised after the move and the unlock, leaving the tree unlocked with
    the reaper's files in it and a traceback. MEASURED."""
    wt = reaper_repo.wt_branch_merged
    _git(reaper_repo.repo, "config", "core.quotePath", "false")
    bad = os.fsdecode(b"bad-\xff.txt")
    (wt / bad).write_text("raw name\n")
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    report: dict = {}
    assert wl._recover("wt_branch_merged", reaper_repo.repo, report) is True
    assert report.get("mode") == "reattached", report
    assert (wt / bad).read_text() == "raw name\n"
    assert not (wt / ".trash_meta.json").exists()


def test_a_git_that_cannot_answer_does_not_destroy_the_index(
    reaper_repo,
    tmp_path,
    monkeypatch,
):
    """A verify step that merely FAILED to run (a timeout on a slow disk) sent
    recovery to the recreate, whose `worktree add --force` replaced the
    registration and the only complete copy of the staged state with it. MEASURED."""
    repo = reaper_repo.repo
    wt = reaper_repo.wt_branch_merged
    (wt / "a.txt").write_text("STAGED\n")
    _git(wt, "add", "a.txt")
    _trash_dirty(reaper_repo, tmp_path, monkeypatch, edit="WORKTREE\n")
    real = wl._run_git

    def _silent(root, args, *, timeout):
        if "--absolute-git-dir" in args:
            return None
        return real(root, args, timeout=timeout)

    monkeypatch.setattr(wl, "_run_git", _silent)
    assert wl._recover("wt_branch_merged", repo, {}) is False
    assert not wt.exists()
    assert _is_locked(repo, wt), "the history anchor was not put back"

    monkeypatch.setattr(wl, "_run_git", real)
    report: dict = {}
    assert wl._recover("wt_branch_merged", repo, report) is True
    assert report.get("mode") == "reattached", report
    assert _git(wt, "show", ":a.txt") == "STAGED\n"
    assert (wt / "a.txt").read_text() == "WORKTREE\n"


def test_messages_name_the_stored_archive_not_its_scratch_copy(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
):
    """For a tarball the message named `.extract-…`, which `_recover` deletes on
    the way out, at exactly the moment the user needs the real location. Here the
    registration is gone, so the edits cannot come back, and the kept archive is
    what the message has to name. (The patch write is also made to fail, so no
    snapshot file exists to be named instead.)"""
    wt = reaper_repo.wt_branch_merged
    (wt / "a.txt").write_text("STAGED\n")
    _git(wt, "add", "a.txt")
    real_open = os.open

    def _enospc(path, *a, **k):
        if str(path).endswith("/.dirty.patch"):
            raise OSError(28, "No space left on device")
        return real_open(path, *a, **k)

    monkeypatch.setattr(wl.os, "open", _enospc)
    _trash_dirty(reaper_repo, tmp_path, monkeypatch, edit="WORKTREE\n")
    monkeypatch.setattr(wl.os, "open", real_open)
    (archive,) = (tmp_path / "trash").glob("wt_branch_merged*.tar.gz")
    _drop_registration(reaper_repo.repo, wt)
    report: dict = {}
    assert wl._recover("wt_branch_merged", reaper_repo.repo, report) is True
    assert report.get("incomplete") is True, report
    err = capsys.readouterr().err
    assert str(archive) in err, err
    assert ".extract-" not in err, err


def test_a_reattach_onto_a_moved_branch_is_flagged(reaper_repo, tmp_path, monkeypatch, capsys):
    """The tree is exactly as archived, but the branch moved, so its staged
    changes now read as reverting the other side's commits. Exit 2, and say so."""
    repo = reaper_repo.repo
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    _git(repo, "update-ref", "refs/heads/merged-br", reaper_repo.c1)
    report: dict = {}
    assert wl._recover("wt_branch_merged", repo, report) is True
    err = capsys.readouterr().err
    assert report.get("mode") == "reattached"
    assert report.get("incomplete") is True
    assert "MOVED" in err, err


def test_run_git_survives_a_raw_non_utf8_name(tmp_path):
    """git prints a raw name with core.quotePath off, and a strict decode raised
    out of `_run_git`. The surrogates map back to the bytes."""
    repo = tmp_path / "raw"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _git(repo, "config", "core.quotePath", "false")
    name = os.fsdecode(b"bad-\xff.txt")
    (repo / name).write_text("x\n")
    out = wl._run_git(repo, ["ls-files", "--others"], timeout=30)
    assert out is not None and out.strip() == name


def test_an_unreadable_registration_pointer_changes_nothing(reaper_repo, tmp_path, monkeypatch):
    """A registration that could not be READ was treated as absent, and the recreate
    replaced it and the archived index with it. An unanswered question now stops the
    recovery with nothing changed."""
    _disable_compression(monkeypatch)
    wt = reaper_repo.wt_branch_merged
    (wt / "a.txt").write_text("STAGED\n")
    _git(wt, "add", "a.txt")
    _trash_dirty(reaper_repo, tmp_path, monkeypatch, edit="WORKTREE\n")
    pointer = _only_entry(tmp_path) / ".git"
    os.chmod(pointer, 0o000)
    try:
        assert wl._recover("wt_branch_merged", reaper_repo.repo, {}) is False
        assert not wt.exists()
        assert _is_locked(reaper_repo.repo, wt), "the history anchor was released"
    finally:
        os.chmod(pointer, 0o644)
    report: dict = {}
    assert wl._recover("wt_branch_merged", reaper_repo.repo, report) is True
    assert report.get("mode") == "reattached", report
    assert _git(wt, "show", ":a.txt") == "STAGED\n"


def test_a_non_utf8_worktree_name_still_reattaches(reaper_repo, tmp_path, monkeypatch):
    """Git writes a worktree's `.git` pointer and its admin `gitdir` byte for byte, and
    a strict decode of a non-UTF-8 name sent recovery down the lossy recreate."""
    repo = reaper_repo.repo
    name = os.fsdecode(b"wt-raw-\xff")
    wt = tmp_path / name
    _git(repo, "worktree", "add", "-q", "-b", "raw-br", str(wt), reaper_repo.c0)
    (wt / "a.txt").write_text("STAGED RAW\n")
    _git(wt, "add", "a.txt")
    trash = tmp_path / "trash"
    trash.mkdir(exist_ok=True)
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    assert wl._trash_worktree(_wt_by_path(repo, wt), repo, lane="unmerged") is True
    report: dict = {}
    assert wl._recover("wt-raw-", repo, report) is True
    assert report.get("mode") == "reattached", report
    assert _git(wt, "show", ":a.txt") == "STAGED RAW\n"


def test_a_reattach_that_cannot_remove_the_reapers_files_is_incomplete(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
):
    """With the tree's root not writable the reaper's metadata stays in it, and the
    recovery claimed an exact state with exit 0."""
    _disable_compression(monkeypatch)
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    entry = _only_entry(tmp_path)
    wt = reaper_repo.wt_branch_merged
    real_place = wl._place_tree

    # Read-only only AFTER the tree is placed: Linux needs write permission on a
    # directory to re-parent it, so a read-only archive entry never gets that far.
    def place_then_lock(src, dest):
        moved = real_place(src, dest)
        os.chmod(dest, 0o555)
        return moved

    monkeypatch.setattr(wl, "_place_tree", place_then_lock)
    report: dict = {}
    try:
        assert wl._recover("wt_branch_merged", reaper_repo.repo, report) is True
    finally:
        os.chmod(wt if wt.exists() else entry, 0o755)
    assert report.get("mode") == "reattached", report
    assert report.get("incomplete") is True
    assert (wt / ".trash_meta.json").exists(), "the precondition did not hold"
    assert "exactly as archived" not in capsys.readouterr().out


def test_a_worktree_meta_that_cannot_be_renamed_back_is_reported(tmp_path):
    """The worktree's own `.trash_meta.json`, set aside at archive time, could fail to
    get its name back and the caller was never told."""
    dest = tmp_path / "dest"
    dest.mkdir()
    aside = ".trash_meta.json.from-worktree-1"
    (dest / aside).write_text("MINE\n")
    os.chmod(dest, 0o555)
    try:
        assert wl._restore_preserved_meta(dest, {"preserved_meta": aside}) is False
    finally:
        os.chmod(dest, 0o755)
    assert wl._restore_preserved_meta(dest, {"preserved_meta": aside}) is True
    assert (dest / ".trash_meta.json").read_text() == "MINE\n"


def test_a_meta_that_did_not_come_back_makes_the_recovery_incomplete(
    reaper_repo,
    tmp_path,
    monkeypatch,
):
    """A reattach must report a worktree file left under its aside name."""
    _disable_compression(monkeypatch)
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    monkeypatch.setattr(wl, "_restore_preserved_meta", lambda *_a: False)
    report: dict = {}
    assert wl._recover("wt_branch_merged", reaper_repo.repo, report) is True
    assert report.get("mode") == "reattached", report
    assert report.get("incomplete") is True


@pytest.mark.parametrize("break_it", ["head_missing", "gitdir_unreadable", "git_silent"])
def test_every_unanswered_registration_check_is_unknown(
    reaper_repo,
    tmp_path,
    monkeypatch,
    break_it,
):
    """Every check `_reattach_target` could not ANSWER must come back unknown, never
    absent: absent sends recovery to the recreate, which replaces the registration."""
    _disable_compression(monkeypatch)
    wt = _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    entry = _only_entry(tmp_path)
    state, admin = wl._reattach_target(entry, str(wt), reaper_repo.repo)
    assert state == "ok", state
    if break_it == "head_missing":
        (admin / "HEAD").rename(admin / "HEAD.aside")
    elif break_it == "gitdir_unreadable":
        os.chmod(admin / "gitdir", 0o000)
    else:
        monkeypatch.setattr(wl, "_run_git", lambda *_a, **_k: None)
    try:
        assert wl._reattach_target(entry, str(wt), reaper_repo.repo) == ("unknown", None)
    finally:
        if break_it == "head_missing":
            (admin / "HEAD.aside").rename(admin / "HEAD")
        elif break_it == "gitdir_unreadable":
            os.chmod(admin / "gitdir", 0o644)


def test_a_clean_reattach_says_what_it_checked(reaper_repo, tmp_path, monkeypatch, capsys):
    """CONTROL for the incomplete cases: a clean archive reattaches, names no
    snapshot file, and prints what it checked — never that it is exact."""
    _disable_compression(monkeypatch)
    trash = tmp_path / "trash"
    trash.mkdir(exist_ok=True)
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    wt = reaper_repo.wt_branch_merged
    assert wl._trash_worktree(_wt_by_path(reaper_repo.repo, wt), reaper_repo.repo) is True
    capsys.readouterr()
    report: dict = {}
    assert wl._recover("wt_branch_merged", reaper_repo.repo, report) is True
    assert report.get("mode") == "reattached" and not report.get("incomplete"), report
    out, err = capsys.readouterr()
    assert ("Checked: this archive holds the lock, HEAD is the recorded commit, the "
            "index is present") in out, out
    assert "not verified against the archive" in out, out
    assert "exact" not in (out + err).lower(), out + err
    assert ".dirty.patch" not in out + err


def test_recover_survives_a_strict_stdout_with_a_non_utf8_name(
    reaper_repo,
    tmp_path,
    monkeypatch,
):
    """Under a locale whose stdout is strict, printing a non-UTF-8 path raised after
    the tree had moved. pytest's own capture hides this, so stdout is replaced with a
    strict stream and `main()` is driven directly. The dirty reattach also names
    the reaper's snapshot file, whose path carries the same raw name."""
    import io

    repo = reaper_repo.repo
    wt = tmp_path / os.fsdecode(b"wt-raw-\xfe")
    _git(repo, "worktree", "add", "-q", "-b", "raw-br3", str(wt), reaper_repo.c0)
    (wt / "a.txt").write_text("EDIT\n")
    trash = tmp_path / "trash"
    trash.mkdir(exist_ok=True)
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    assert wl._trash_worktree(_wt_by_path(repo, wt), repo, lane="unmerged") is True
    monkeypatch.setattr(wl, "_repo_root", lambda: repo)
    monkeypatch.setattr(sys, "argv", ["worktree_lifecycle.py", "--recover", "wt-raw-"])
    raw = io.BytesIO()
    strict = io.TextIOWrapper(raw, encoding="utf-8", errors="strict")
    monkeypatch.setattr(sys, "stdout", strict)
    assert wl.main() == 0
    strict.flush()
    assert b"wt-raw-" in raw.getvalue()
    assert b".dirty.patch" in raw.getvalue()
    assert (wt / "a.txt").read_text() == "EDIT\n"


def _edit_meta(entry: Path, **changes) -> None:
    meta_file = entry / ".trash_meta.json"
    meta = json.loads(meta_file.read_text())
    meta.update(changes)
    meta_file.write_text(json.dumps(meta))


def test_a_second_recovery_of_a_kept_archive_is_not_called_exact(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
):
    """A recovery unlocks the registration while a compressed archive is kept. A
    second recovery of that archive then found the registration unlocked, its index
    changed by later work, and still reported an exact restore (MEASURED)."""
    repo = reaper_repo.repo
    wt = _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    assert wl._recover("wt_branch_merged", repo, {}) is True
    (wt / "later.txt").write_text("later\n")
    _git(wt, "add", "later.txt")
    shutil.rmtree(wt)
    capsys.readouterr()
    report: dict = {}
    assert wl._recover("wt_branch_merged", repo, report) is True
    out, err = capsys.readouterr()
    assert report.get("incomplete") is True, report
    assert "Checked:" not in out, "the checked-summary is printed only when no problem was named"
    assert "not held by this archive" in err


def test_a_failed_copy_never_removes_a_directory_it_did_not_make(tmp_path, monkeypatch):
    """Across filesystems the tree is copied; if something appeared at the
    destination meanwhile, the failed copy removed it as its own partial copy."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "f.txt").write_text("archived\n")
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "theirs.txt").write_text("somebody else's\n")

    def cross_fs(_a, _b):
        raise OSError(errno.EXDEV, "cross-device link")

    monkeypatch.setattr(wl.os, "rename", cross_fs)
    with pytest.raises(FileExistsError):
        wl._place_tree(src, dest)
    assert (dest / "theirs.txt").read_text() == "somebody else's\n"
# ─── new behaviour: what recovery says when it cannot restore the edits ──────


def test_a_dirty_archive_without_its_registration_exits_2_and_names_the_archive(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
):
    """No registration means no reattach, and the recreate cannot bring uncommitted
    tracked edits back. That used to exit 0 with a generic note. It now exits 2,
    names the kept archive, and names the reaper's snapshot file that came back
    as an untracked file — with no command recipe to paste."""
    repo = reaper_repo.repo
    wt = _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    (archive,) = (tmp_path / "trash").glob("wt_branch_merged*.tar.gz")
    _drop_registration(repo, wt)
    monkeypatch.setattr(wl, "_repo_root", lambda: repo)
    monkeypatch.setattr(sys, "argv", ["worktree_lifecycle.py", "--recover", "wt_branch_merged"])
    capsys.readouterr()
    assert wl.main() == 2
    out, err = capsys.readouterr()
    assert "NOT restored" in err, err
    assert str(archive) in err, err
    assert str(wt / ".dirty.patch") in err, err
    assert "git apply" not in err, "no command recipe"
    assert f"Archive kept at {archive}" in out, out
    assert archive.exists()


def test_a_clean_archive_without_its_registration_still_exits_0(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
):
    """CONTROL for the one above: nothing uncommitted means nothing was lost."""
    repo = reaper_repo.repo
    trash = tmp_path / "trash"
    trash.mkdir(exist_ok=True)
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    wt = reaper_repo.wt_branch_merged
    assert wl._trash_worktree(_wt_by_path(repo, wt), repo) is True
    _drop_registration(repo, wt)
    monkeypatch.setattr(wl, "_repo_root", lambda: repo)
    monkeypatch.setattr(sys, "argv", ["worktree_lifecycle.py", "--recover", "wt_branch_merged"])
    assert wl.main() == 0
    assert "NOT restored" not in capsys.readouterr().err


def _snapshot(paths: list[Path]) -> list[tuple[str, float]]:
    return sorted(
        (str(p), p.lstat().st_mtime)
        for root in paths
        if root.exists()
        for p in [root, *root.rglob("*")]
    )


@pytest.mark.parametrize("registered", [True, False], ids=["reattach", "recreate"])
def test_dry_run_describes_what_a_real_recovery_would_do(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
    registered,
):
    """The preview must say WHICH recovery a real run takes: a reattach when the
    registration survives, otherwise a recreate that does NOT restore the edits
    and exits 2. It stays read-only either way."""
    repo = reaper_repo.repo
    wt = _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    (archive,) = (tmp_path / "trash").glob("wt_branch_merged*.tar.gz")
    if not registered:
        _drop_registration(repo, wt)
    # `_recover` creates the lifecycle lock file on first use, dry run or not;
    # create it first so the snapshot compares only what a recovery would touch.
    with wl._lifecycle_lock() as held:
        assert held
    admin_root = repo / ".git" / "worktrees"
    before = _snapshot([tmp_path / "trash", admin_root])
    lock_before = _is_locked(repo, wt)
    capsys.readouterr()
    assert wl._recover("wt_branch_merged", repo, {}, dry_run=True) is True
    out, err = capsys.readouterr()
    said = out + err
    if registered:
        assert "WOULD REATTACH" in said, said
        assert "NOT be restored" not in said, said
    else:
        assert "WOULD REATTACH" not in said, said
        assert "WOULD RECOVER" in said, said
        assert "NOT be restored" in said and "exit 2" in said, said
        assert str(archive) in said, said
    assert not wt.exists()
    assert _snapshot([tmp_path / "trash", admin_root]) == before
    assert _is_locked(repo, wt) is lock_before


def test_reattach_target_is_unknown_when_the_pointer_cannot_be_stat_ed(
    tmp_path,
    monkeypatch,
):
    """On Python 3.12 `Path.is_file()` RAISES PermissionError (only ENOENT-like
    errors are swallowed). Uncaught, that aborted recovery with a traceback; read as
    "no file" it would have sent recovery to the recreate. It is UNKNOWN."""
    entry = tmp_path / "entry"
    entry.mkdir()
    (entry / ".git").write_text("gitdir: /nowhere\n")
    real_is_file = Path.is_file

    def _denied(self):
        if self.name == ".git":
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", _denied)
    assert wl._reattach_target(entry, str(tmp_path / "wt"), tmp_path) == ("unknown", None)


def test_registration_lock_cannot_answer_when_a_gitdir_is_unreadable(
    reaper_repo,
    tmp_path,
    monkeypatch,
):
    """An unreadable `gitdir` may be the very registration being asked about, so
    skipping it answered "no registration, no lock" — which lets a recovery go
    ahead against another archive's registration. It is "could not read"."""
    wt = _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    (admin,) = [
        a
        for a in (reaper_repo.repo / ".git" / "worktrees").iterdir()
        if a.name == "wt_branch_merged"
    ]
    os.chmod(admin / "gitdir", 0o000)
    try:
        assert wl._registration_lock(str(wt), reaper_repo.repo) == (False, None)
    finally:
        os.chmod(admin / "gitdir", 0o644)
    read, reason = wl._registration_lock(str(wt), reaper_repo.repo)
    assert read is True and reason is not None


def test_a_failed_unlock_after_reattach_is_incomplete(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
):
    """The reattach unlocked its registration without checking the answer, so a
    failed unlock left a worktree still locked as an archive anchor while the
    recovery claimed a clean, exact restore."""
    repo = reaper_repo.repo
    wt = _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    real = wl._run_git

    def _unlock_fails(root, args, *, timeout):
        if args[:2] == ["worktree", "unlock"]:
            return None
        return real(root, args, timeout=timeout)

    monkeypatch.setattr(wl, "_run_git", _unlock_fails)
    capsys.readouterr()
    report: dict = {}
    assert wl._recover("wt_branch_merged", repo, report) is True
    assert report.get("mode") == "reattached", report
    assert report.get("incomplete") is True, report
    out, err = capsys.readouterr()
    assert "still locked" in err, err
    assert "exactly as archived" not in out
    assert _is_locked(repo, wt), "precondition: the unlock really did not happen"


def test_a_failed_reattach_keeps_a_lock_expiry_and_the_sweep_recognise(
    reaper_repo,
    tmp_path,
    monkeypatch,
):
    """After a reattach that could not verify, the registration must still carry
    a lock reason that `_archive_entry_from_reason` parses back to THIS archive:
    expiry and the zero-drop sweep find anchors only through that parse, so any
    other wording leaves an archive whose anchor nothing recognises."""
    repo = reaper_repo.repo
    wt = _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    (archive,) = (tmp_path / "trash").glob("wt_branch_merged*.tar.gz")
    real = wl._run_git

    def _silent(root, args, *, timeout):
        if "--absolute-git-dir" in args:
            return None
        return real(root, args, timeout=timeout)

    monkeypatch.setattr(wl, "_run_git", _silent)
    assert wl._recover("wt_branch_merged", repo, {}) is False
    assert not wt.exists()
    locked = repo / ".git" / "worktrees" / "wt_branch_merged" / "locked"
    reason = locked.read_text(encoding="utf-8", errors="surrogateescape").rstrip("\n")
    assert wl._archive_entry_from_reason(reason) == archive.name.removesuffix(".tar.gz"), reason


def test_a_relock_that_fails_after_a_failed_recovery_is_said_out_loud(
    reaper_repo, tmp_path, monkeypatch, capsys,
):
    """The recreate path unlocks the anchor so `worktree add --force` can take the
    path, and re-locks it when that fails. The re-lock's answer was never read, so a
    failure left the archive's commits one prune or gc from collection, in silence."""
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    wt = reaper_repo.wt_branch_merged
    assert wl._trash_worktree(_wt_by_path(reaper_repo.repo, wt), reaper_repo.repo) is True

    real_run, real_git = subprocess.run, wl._run_git

    def _add_always_fails(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["git", "worktree", "add"]:
            return subprocess.CompletedProcess(cmd, 1, "", "simulated add failure")
        return real_run(cmd, *args, **kwargs)

    def _lock_fails(root, args, *, timeout):
        if args[:2] == ["worktree", "lock"]:
            return None
        return real_git(root, args, timeout=timeout)

    def _copy_always_fails(*_a, **_k):
        raise OSError("simulated copy failure")

    monkeypatch.setattr(subprocess, "run", _add_always_fails)
    monkeypatch.setattr(wl.shutil, "copytree", _copy_always_fails)
    monkeypatch.setattr(wl, "_run_git", _lock_fails)
    monkeypatch.setattr(wl, "_reattach_target", lambda *_a: ("absent", None))
    capsys.readouterr()
    report: dict = {}
    assert wl._recover("wt_branch_merged", reaper_repo.repo, report) is False
    assert not _is_locked(reaper_repo.repo, wt), "precondition: the re-lock really failed"
    assert report.get("incomplete") is True, report
    err = capsys.readouterr().err
    assert "UNLOCKED" in err, err


def test_a_printed_restore_command_quotes_the_branch(
    reaper_repo,
    tmp_path,
    monkeypatch,
    capsys,
):
    """Git accepts shell syntax in a branch name, so the command recovery prints for
    restoring a deleted branch must carry it as ONE word, or pasting it runs it."""
    wt = reaper_repo.wt_branch_merged
    odd = "q;x"
    _git(wt, "switch", "-q", "-c", odd)
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    _git(reaper_repo.repo, "update-ref", "-d", f"refs/heads/{odd}")
    assert wl._recover("wt_branch_merged", reaper_repo.repo) is True
    err = capsys.readouterr().err
    line = next(ln for ln in err.splitlines() if ln.startswith("    git -C"))
    # punctuation_chars: plain shlex.split reads `;` as a word character, which
    # made this assertion pass on the unquoted form too.
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    words = list(lexer)
    assert words[-3:] == ["branch", odd, reaper_repo.c0], words


def test_an_unrecorded_aside_meta_is_named_not_left_silently(tmp_path, capsys):
    """With no record of where the worktree's own `.trash_meta.json` went, a file
    under the aside name is named and the recovery is not reported exact."""
    dest = tmp_path / "dest"
    dest.mkdir()
    assert wl._restore_preserved_meta(dest, {}) is True
    (dest / ".trash_meta.json.from-worktree-1").write_text("MINE\n")
    assert wl._restore_preserved_meta(dest, {}) is False
    assert ".trash_meta.json.from-worktree-1" in capsys.readouterr().err
    assert (dest / ".trash_meta.json.from-worktree-1").read_text() == "MINE\n"


def test_the_aside_name_is_recorded_even_if_the_final_meta_write_fails(
    reaper_repo,
    tmp_path,
    monkeypatch,
):
    """The final metadata rewrite can fail after the tree has moved, so the aside
    name must already be in the record before it runs: it is chosen before the move
    and written by the FIRST metadata write. The final write is atomic, so its
    failure leaves the earlier copy whole rather than a truncated file."""
    _disable_compression(monkeypatch)
    wt = reaper_repo.wt_branch_merged
    (wt / ".trash_meta.json").write_text("MINE\n")
    real_atomic = wl._atomic_write_text
    failed = []
    staging_writes = []

    def failing_final(path, text, **kw):
        if path.name == ".trash_meta.json" and path.parent.parent == tmp_path / "trash":
            failed.append(path)
            raise OSError(errno.EIO, "injected")
        if path.name.endswith(".meta.staging"):
            staging_writes.append(path)
            if len(staging_writes) > 1:  # only the FIRST write may carry the record
                raise OSError(errno.EIO, "injected")
        return real_atomic(path, text, **kw)

    monkeypatch.setattr(wl, "_atomic_write_text", failing_final)
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    monkeypatch.setattr(wl, "_atomic_write_text", real_atomic)
    assert failed, "the injection must have reached the final rewrite"
    entry = _only_entry(tmp_path)
    meta = json.loads((entry / ".trash_meta.json").read_text())
    assert meta.get("preserved_meta") == ".trash_meta.json.from-worktree-1", meta
    assert (entry / ".trash_meta.json.from-worktree-1").read_text() == "MINE\n"


# ─── recovery reports what it checked, and keeps every plain entry ───────────


def _admin_of(wt: Path) -> Path:
    """The registration (admin directory) of a live worktree."""
    return Path(_git(wt, "rev-parse", "--absolute-git-dir").strip())


def _recover_main(monkeypatch, repo: Path, tmp_path: Path, *, dry_run: bool = False,
                  name: str = "wt_branch_merged") -> int:
    argv = ["worktree_lifecycle.py", "--recover", name] + (["--dry-run"] if dry_run else [])
    return _run_main(monkeypatch, repo, tmp_path / "trash", argv=tuple(argv))


def _fail_worktree_add(monkeypatch) -> None:
    real_run = subprocess.run

    def _add_fails(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["git", "worktree", "add"]:
            return subprocess.CompletedProcess(cmd, 1, "", "simulated add failure")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _add_fails)


def test_a_missing_index_is_reported_not_rewritten_and_exits_2(
    reaper_repo, tmp_path, monkeypatch, capsys,
):
    """With the registration's index deleted, the binding and HEAD checks still pass
    (MEASURED), so recovery used to claim the staged state survived. The files are
    as archived; the index is not, and that is said, not repaired."""
    wt = reaper_repo.wt_branch_merged
    admin = _admin_of(wt)
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    (admin / "index").unlink()
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path, dry_run=True) == 0
    preview = capsys.readouterr().out
    assert "a real run would report: The registration's index is missing" in preview
    assert "and exit 2" in preview
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path) == 2
    out, err = capsys.readouterr()
    assert "index is missing" in err and "Checked:" not in out, (out, err)
    assert not (admin / "index").exists(), "recovery must not rewrite a missing index"
    assert (wt / "a.txt").read_text() == "DIRTY EDIT\n"


def test_a_moved_branch_is_reported_alike_by_the_preview_and_the_real_run(
    reaper_repo, tmp_path, monkeypatch, capsys,
):
    """The preview used to promise a clean reattach for a branch that had moved,
    which the real run then flagged. Both now take the same read-only step."""
    wt = _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    _git(reaper_repo.repo, "update-ref", "refs/heads/merged-br", reaper_repo.c1)
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path, dry_run=True) == 0
    preview = capsys.readouterr().out
    assert "a real run would report: The branch has MOVED since archiving" in preview
    assert "and exit 2" in preview
    assert not wt.exists(), "a preview places nothing"
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path) == 2
    assert "branch has MOVED since archiving" in capsys.readouterr().err


@pytest.mark.parametrize("unanswered", ["head", "index"])
def test_an_unanswered_check_stops_before_anything_moves(
    reaper_repo, tmp_path, monkeypatch, capsys, unanswered,
):
    """A check that could not be ANSWERED is not a problem to report after the
    move: the run stops with the tree still in the trash and the lock in place."""
    wt = reaper_repo.wt_branch_merged
    admin = _admin_of(wt)
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    if unanswered == "head":
        real_rc = wl._run_git_rc

        def _silent(cwd, args, *, timeout):
            if args and args[0].startswith("--git-dir="):
                return None, ""
            return real_rc(cwd, args, timeout=timeout)

        monkeypatch.setattr(wl, "_run_git_rc", _silent)
    else:
        real_lstat = os.lstat

        def _denied(path, *a, **k):
            if Path(path) == admin / "index":
                raise PermissionError(errno.EACCES, "injected", str(path))
            return real_lstat(path, *a, **k)

        monkeypatch.setattr(wl.os, "lstat", _denied)
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path) == 1
    assert "Nothing was changed" in capsys.readouterr().err
    assert not wt.exists()
    assert list((tmp_path / "trash").glob("wt_branch_merged*.tar.gz"))
    assert _is_locked(reaper_repo.repo, wt), "the archive's anchor must stay locked"


def test_a_failed_atomic_write_keeps_the_old_file_and_leaves_no_temp(tmp_path, monkeypatch):
    """A truncating write that fails leaves a file nobody can parse; the replacement
    either lands whole or not at all."""
    target = tmp_path / "meta.json"
    target.write_text('{"ok": 1}')

    def _no_replace(*_a, **_k):
        raise OSError(errno.ENOSPC, "injected")

    monkeypatch.setattr(wl.os, "replace", _no_replace)
    with pytest.raises(OSError):
        wl._atomic_write_text(target, '{"new": 2}')
    assert json.loads(target.read_text()) == {"ok": 1}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["meta.json"]


def test_a_reap_whose_first_metadata_write_fails_changes_nothing(
    reaper_repo, tmp_path, monkeypatch,
):
    """The first write is the one whose failure stops the reap, which is why the
    aside name is recorded there."""
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    wt = reaper_repo.wt_branch_merged

    def _full_disk(path, text, **kw):
        raise OSError(errno.ENOSPC, "injected")

    monkeypatch.setattr(wl, "_atomic_write_text", _full_disk)
    assert wl._trash_worktree(_wt_by_path(reaper_repo.repo, wt), reaper_repo.repo) is False
    assert wt.is_dir() and (wt / "a.txt").exists()
    left = [p.name for p in trash.iterdir() if p.name not in ("logs", wl.LIFECYCLE_LOCK_NAME)]
    assert left == [], f"a failed reap left {left} in the trash (a claimed name or a staging file)"


def test_no_metadata_temp_is_ever_created_inside_the_archived_tree(
    reaper_repo, tmp_path, monkeypatch,
):
    """The final metadata rewrite happens after the tree moved into the trash. A temp
    written beside it would be archived with it if the process died in between."""
    real_open = os.open
    created: list[Path] = []

    def _spy(path, flags, *a, **k):
        if flags & os.O_CREAT and str(path).endswith(".tmp"):
            created.append(Path(path))
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(wl.os, "open", _spy)
    wt = reaper_repo.wt_branch_merged
    (wt / ".trash_meta.json").write_text("MINE\n")  # exercises every metadata write
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    assert len(created) >= 3, f"the spy saw {created}; it is not watching the writes"
    assert all(p.parent == tmp_path / "trash" for p in created), created


def test_a_worktree_file_that_only_looks_like_an_aside_name_is_left_alone(
    reaper_repo, tmp_path, monkeypatch, capsys,
):
    """A worktree with no `.trash_meta.json` of its own records that nothing was set
    aside, so a file of its own that merely LOOKS like an aside name is neither
    renamed nor reported, and the recovery exits 0."""
    wt = reaper_repo.wt_branch_merged
    (wt / ".trash_meta.json.from-worktree-1").write_text("MINE\n")
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path) == 0
    assert (wt / ".trash_meta.json.from-worktree-1").read_text() == "MINE\n"
    assert not (wt / ".trash_meta.json").exists()
    assert "from-worktree" not in capsys.readouterr().err


def test_the_recreate_gives_the_worktrees_own_meta_its_name_back(
    reaper_repo, tmp_path, monkeypatch,
):
    """Without its registration the worktree is recreated, and its own
    `.trash_meta.json`, set aside at archive time, came back under the aside name."""
    wt = reaper_repo.wt_branch_merged
    (wt / ".trash_meta.json").write_text("MY OWN META\n")
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    _drop_registration(reaper_repo.repo, wt)
    # Exit 2: the archive held a tracked edit a recreate cannot restore.
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path) == 2
    assert (wt / ".trash_meta.json").read_text() == "MY OWN META\n"
    assert not (wt / ".trash_meta.json.from-worktree-1").exists()


def test_a_plain_entry_is_kept_after_a_recreate_even_when_recorded_clean(
    reaper_repo, tmp_path, monkeypatch, capsys,
):
    """Whether an entry held uncommitted changes is sampled BEFORE the move, so an
    edit made in between went into the entry while the metadata said clean. The
    recreate does not carry it, and deleting the entry deleted the only copy."""
    _disable_compression(monkeypatch)
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    wt = reaper_repo.wt_branch_merged
    assert wl._trash_worktree(_wt_by_path(reaper_repo.repo, wt), reaper_repo.repo) is True
    entry = _only_entry(tmp_path)
    assert json.loads((entry / ".trash_meta.json").read_text())["had_uncommitted_changes"] is False
    (entry / "a.txt").write_text("LATE EDIT\n")  # landed after the sample
    _drop_registration(reaper_repo.repo, wt)
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path) == 0
    assert (wt / "a.txt").read_text() == "a\n"
    assert (entry / "a.txt").read_text() == "LATE EDIT\n", "the only copy was deleted"
    assert f"kept at {entry}" in capsys.readouterr().out


def test_the_plain_directory_fallback_copies_keeps_the_entry_and_exits_2(
    reaper_repo, tmp_path, monkeypatch, capsys,
):
    """When nothing can be checked out, the files are COPIED into a plain directory,
    the entry stays, and the run is incomplete: a directory whose `.git` leads
    nowhere is not the worktree that was archived."""
    _disable_compression(monkeypatch)
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    wt = reaper_repo.wt_branch_merged
    assert wl._trash_worktree(_wt_by_path(reaper_repo.repo, wt), reaper_repo.repo) is True
    entry = _only_entry(tmp_path)
    _drop_registration(reaper_repo.repo, wt)
    _fail_worktree_add(monkeypatch)
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path) == 2
    assert entry.is_dir() and (entry / "a.txt").exists(), "the entry must be kept"
    assert (wt / "a.txt").read_text() == "a\n"
    assert not (wt / ".trash_meta.json").exists(), "the reaper's metadata is not the tree's"
    assert "PLAIN DIRECTORY" in capsys.readouterr().err


def test_the_fallback_preview_says_copy_and_exit_2_and_no_lost_edits_note(
    reaper_repo, tmp_path, monkeypatch, capsys,
):
    """The preview of an unresolvable ref used to describe a move that consumed the
    entry and add a lost-edits note the fallback never prints. It now says what the
    real run then does: copy, keep the entry, exit 2."""
    _disable_compression(monkeypatch)
    wt = _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    entry = _only_entry(tmp_path)
    _drop_registration(reaper_repo.repo, wt)
    _edit_meta(entry, branch="", detached=True, commit="0" * 40)
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path, dry_run=True) == 0
    preview = capsys.readouterr().out
    assert "COPY the files into a PLAIN DIRECTORY" in preview and "exit 2" in preview
    assert "NOT be restored" not in preview
    assert f"KEPT at {entry}" in preview
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path) == 2
    assert entry.is_dir()


def test_an_unrecorded_aside_file_is_previewed_as_the_real_run_reports_it(
    reaper_repo, tmp_path, monkeypatch, capsys,
):
    """Every archive made before the aside name was recorded has no
    `preserved_meta` key. The real run then names any aside-looking file and exits
    2; the preview used to print a clean `checked:` line for the same archive."""
    _disable_compression(monkeypatch)
    wt = reaper_repo.wt_branch_merged
    (wt / ".trash_meta.json").write_text("MY OWN META\n")
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    entry = _only_entry(tmp_path)
    meta = json.loads((entry / ".trash_meta.json").read_text())
    del meta["preserved_meta"]  # as an archive from before the field existed
    (entry / ".trash_meta.json").write_text(json.dumps(meta))
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path, dry_run=True) == 0
    preview = capsys.readouterr().out
    assert "a name the archive did not record" in preview and "and exit 2" in preview, preview
    assert "checked:" not in preview
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path) == 2
    assert "a name the archive did not record" in capsys.readouterr().err
    assert (wt / ".trash_meta.json.from-worktree-1").read_text() == "MY OWN META\n"


def test_a_detached_head_naming_a_missing_commit_is_not_called_the_recorded_commit(
    reaper_repo, tmp_path, monkeypatch, capsys,
):
    """MEASURED, git 2.43: `rev-parse --verify -q HEAD` exits 0 and echoes the sha
    back when a detached HEAD names an object that does not exist. Asked as
    `HEAD^{commit}`, it exits 1, so the run reports it rather than printing that
    HEAD is the recorded commit."""
    _disable_compression(monkeypatch)
    wt = reaper_repo.wt_branch_merged
    admin = _admin_of(wt)
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    missing = "deadbeef" * 5
    (admin / "HEAD").write_text(missing + "\n")
    _edit_meta(_only_entry(tmp_path), commit=missing)
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path, dry_run=True) == 0
    preview = capsys.readouterr().out
    assert "no longer exists in this repository" in preview and "and exit 2" in preview
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path) == 2
    out, err = capsys.readouterr()
    assert "no longer exists in this repository" in err and "Checked:" not in out


def test_a_dangling_symlink_at_the_path_is_refused_before_anything_moves(
    reaper_repo, tmp_path, monkeypatch, capsys,
):
    """`exists()` reports a dangling symlink absent, so both runs went ahead; the
    move then failed and the run told the reader to delete "part of a copy" that
    was their own symlink."""
    wt = _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    os.symlink(tmp_path / "nowhere", wt)
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path, dry_run=True) == 1
    assert "already exists" in capsys.readouterr().err
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path) == 1
    err = capsys.readouterr().err
    assert "already exists" in err and "part of a copy" not in err, err
    assert wt.is_symlink() and os.readlink(wt) == str(tmp_path / "nowhere")
    assert list((tmp_path / "trash").glob("wt_branch_merged*.tar.gz"))
    assert _is_locked(reaper_repo.repo, wt)


def test_the_reaper_patch_is_named_by_its_recorded_name_not_its_suffix(
    reaper_repo, tmp_path, monkeypatch, capsys,
):
    """The reaper writes its snapshot under the first FREE name. A worktree holding
    only `.dirty.patch.archived-2` leaves `.dirty.patch` free, so that is where the
    snapshot goes. Inferring "the last in the sequence" named the worktree's own
    file as the reaper's and called it safe to delete; the name written is now
    recorded, and only that file is named."""
    _disable_compression(monkeypatch)
    wt = reaper_repo.wt_branch_merged
    (wt / ".dirty.patch.archived-2").write_text("MY OWN PATCH\n")
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    meta = json.loads((_only_entry(tmp_path) / ".trash_meta.json").read_text())
    assert meta["patch_file"] == ".dirty.patch", meta
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path) == 0
    out, err = capsys.readouterr()
    said = out + err
    assert f"{wt / '.dirty.patch'} is the reaper's snapshot" in said, said
    assert str(wt / ".dirty.patch.archived-2") not in said, said
    assert (wt / ".dirty.patch.archived-2").read_text() == "MY OWN PATCH\n"


def test_an_unrecorded_patch_name_is_not_guessed_from_the_suffix(tmp_path, capsys):
    """Without a recorded name (an older archive, or a failed final metadata write)
    the reaper's file cannot be told apart by name, so several candidates are listed
    without picking one. A record of None means no snapshot was written: nothing is
    named."""
    paths = [tmp_path / ".dirty.patch", tmp_path / ".dirty.patch.archived-2"]
    assert wl._name_reaper_patches(paths, "TAIL", file=sys.stdout) is True
    said = capsys.readouterr().out
    assert all(str(p) in said for p in paths), said
    assert "does not record which one" in said and "last one listed" not in said, said
    assert wl._name_reaper_patches(paths, "TAIL", file=sys.stdout, recorded=None) is False
    assert wl._name_reaper_patches(
        paths[1:], "TAIL", file=sys.stdout, recorded=".dirty.patch") is False
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("route", ["reattach", "recreate"])
@pytest.mark.parametrize("compress", [True, False], ids=["archive", "directory"])
def test_a_directory_kept_aside_is_previewed_as_the_real_run_restores_it(
    reaper_repo, tmp_path, monkeypatch, capsys, route, compress,
):
    """A worktree's own `.trash_meta.json` can be a DIRECTORY, and archiving sets it
    aside as one. The preview built its root-name list from files only, so it said
    the recorded entry was missing while the real run renamed it back."""
    if not compress:
        _disable_compression(monkeypatch)
    wt = reaper_repo.wt_branch_merged
    (wt / ".trash_meta.json").mkdir()
    (wt / ".trash_meta.json" / "x").write_text("MINE\n")
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    if route == "recreate":
        _drop_registration(reaper_repo.repo, wt)
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path, dry_run=True) == 0
    preview = capsys.readouterr().out
    assert "no such file" not in preview, preview
    if route == "reattach":
        assert "checked:" in preview, preview
    else:
        assert "would be given its name back" in preview, preview
    _recover_main(monkeypatch, reaper_repo.repo, tmp_path)
    assert "no such file" not in capsys.readouterr().err
    assert (wt / ".trash_meta.json" / "x").read_text() == "MINE\n"


@pytest.mark.parametrize("route", ["reattach", "recreate"])
def test_an_empty_directory_kept_aside_is_previewed_as_each_route_finds_it(
    reaper_repo, tmp_path, monkeypatch, capsys, route,
):
    """The two routes see different roots. A reattach places the whole tree, so an
    EMPTY directory set aside is there and is renamed back. A recreate copies files
    and symlinks only, so it does not come back and the real run reports it
    missing. The preview must say what each route will find."""
    wt = reaper_repo.wt_branch_merged
    (wt / ".trash_meta.json").mkdir()
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    if route == "recreate":
        _drop_registration(reaper_repo.repo, wt)
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path, dry_run=True) == 0
    preview = capsys.readouterr().out
    _recover_main(monkeypatch, reaper_repo.repo, tmp_path)
    err = capsys.readouterr().err
    if route == "reattach":
        assert "no such file" not in preview and "no such file" not in err, (preview, err)
        assert (wt / ".trash_meta.json").is_dir()
    else:
        assert "no such file" in preview and "no such file" in err, (preview, err)


@pytest.mark.parametrize("recorded", ["dirty", "missing"])
def test_a_recreate_says_held_only_when_the_archive_recorded_it(
    reaper_repo, tmp_path, monkeypatch, capsys, recorded,
):
    """Archives made before the dirty flag was recorded carry metadata without it.
    Recovery still treats them as possibly dirty and exits 2, the safe direction,
    but it used to say they HELD uncommitted changes, which nobody checked. MEASURED
    on a live install: every archive taking the recreate path was of that kind."""
    _disable_compression(monkeypatch)
    wt = _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    entry = _only_entry(tmp_path)
    if recorded == "missing":
        meta = json.loads((entry / ".trash_meta.json").read_text())
        del meta["had_uncommitted_changes"]  # as an archive from before the flag
        (entry / ".trash_meta.json").write_text(json.dumps(meta))
    _drop_registration(reaper_repo.repo, wt)
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path, dry_run=True) == 0
    preview = capsys.readouterr().out
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path) == 2
    err = capsys.readouterr().err
    for said in (preview, err):
        assert "NOT" in said and "restored" in said, said
        if recorded == "dirty":
            # The FULL claim: "held uncommitted changes" alone also matches the
            # "does not record whether it held …" sentence.
            assert "archive held uncommitted changes" in said.lower(), said
            assert "does not record" not in said, said
        else:
            assert "does not record whether it held uncommitted changes" in said, said
            assert "archive held uncommitted" not in said.lower(), said


@pytest.mark.parametrize("written", [True, False], ids=["written", "write_failed"])
def test_the_reattach_preview_names_the_snapshot_only_when_there_is_one(
    reaper_repo, tmp_path, monkeypatch, capsys, written,
):
    """The preview promised that the reaper's snapshot would be named whenever the
    archive had a tracked patch to write, including when the write failed and no
    file exists. It now follows the real run's rule: the recorded name, if present."""
    _disable_compression(monkeypatch)
    _trash_dirty(reaper_repo, tmp_path, monkeypatch)
    entry = _only_entry(tmp_path)
    if not written:  # as an archive whose patch write failed
        (entry / ".dirty.patch").unlink()
        _edit_meta(entry, patch_file=None)
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path, dry_run=True) == 0
    preview = capsys.readouterr().out
    if written:
        assert "the reaper's snapshot .dirty.patch inside it would be left in place" in preview
    else:
        assert "snapshot" not in preview, preview
    _recover_main(monkeypatch, reaper_repo.repo, tmp_path)
    said = "".join(capsys.readouterr())
    assert ("is the reaper's snapshot" in said) is written, said


def _archive_unmerged(reaper_repo, tmp_path, monkeypatch, *, compress: bool = False) -> Path:
    """Archive `wt_branch_merged` as it stands, on the unmerged lane (main() puts a
    dirty worktree there); uncompressed by default so the entry can be edited."""
    if not compress:
        _disable_compression(monkeypatch)
    trash = tmp_path / "trash"
    trash.mkdir(exist_ok=True)
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    wt = reaper_repo.wt_branch_merged
    assert wl._trash_worktree(_wt_by_path(reaper_repo.repo, wt), reaper_repo.repo,
                              lane="unmerged") is True
    return wt


@pytest.mark.parametrize("compress", [True, False], ids=["archive", "directory"])
def test_a_recreate_restores_a_nested_trash_meta_json(
    reaper_repo, tmp_path, monkeypatch, capsys, compress,
):
    """#2776: only the reaper's own `.trash_meta.json` sits at the tree's root. A
    worktree's file of that name in a subdirectory was skipped by the recreate
    copy, and by both preview walks, at any depth."""
    wt = reaper_repo.wt_branch_merged
    (wt / "sub").mkdir()
    (wt / "sub" / ".trash_meta.json").write_text("NESTED\n")
    _archive_unmerged(reaper_repo, tmp_path, monkeypatch, compress=compress)
    _drop_registration(reaper_repo.repo, wt)
    capsys.readouterr()
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path, dry_run=True) == 0
    preview = capsys.readouterr().out
    # Exit 2: an untracked-only archive still reports possibly lost edits on a
    # recreate (the safe over-report tracked in #2779); the file must come back.
    assert _recover_main(monkeypatch, reaper_repo.repo, tmp_path) == 2
    out = capsys.readouterr().out
    assert (wt / "sub" / ".trash_meta.json").read_text() == "NESTED\n"
    assert not (wt / ".trash_meta.json").exists(), "the reaper's own metadata stays out"
    restored = re.search(r"Restored (\d+) untracked file", out)
    previewed = re.search(r"WOULD RESTORE (\d+) untracked file", preview)
    assert restored and previewed and restored.group(1) == previewed.group(1), (preview, out)


def test_trash_records_days_cold_in_the_tombstone(reaper_repo, tmp_path, monkeypatch):
    """#2406: the tombstone carries `age_days`, the idle age at archive time, so
    the session notice can say how many days cold the tree was. The fixture
    ages its worktrees 20 days; with `min_idle_days` supplied (as `main` does)
    the figure is the re-read at the archive step, not the classification one."""
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(wl, "TRASH_DIR", trash)
    monkeypatch.setattr(wl, "LOG_DIR", trash / "logs")
    monkeypatch.setattr(wl, "TOMBSTONE_INDEX", tmp_path / "tombstones.jsonl")

    wt = reaper_repo.wt_branch_merged
    assert wl._trash_worktree(
        _wt_by_path(reaper_repo.repo, wt), reaper_repo.repo,
        lane="unmerged", min_idle_days=14,
    ) is True
    assert not wt.exists()

    records = [json.loads(line) for line in wl.TOMBSTONE_INDEX.read_text().splitlines()]
    assert len(records) == 1
    record = records[0]
    assert record["lane"] == "unmerged"
    assert record["original_path"] == str(wt)
    assert record["age_days"] == pytest.approx(20, abs=2)

    # Contract with the reader the guard and the SessionStart hook share:
    # the REAL writer's record formats into a notice naming the recovery.
    notice_spec = importlib.util.spec_from_file_location(
        "worktree_archive_notice_contract",
        _SCRIPT.resolve().parent / "hooks" / "worktree_archive_notice.py",
    )
    notice_mod = importlib.util.module_from_spec(notice_spec)
    notice_spec.loader.exec_module(notice_mod)
    text = notice_mod.format_notice(record)
    assert "unmerged lane" in text
    assert "20d cold" in text
    assert f"--recover {record['name']}" in text
    found = notice_mod.archived_worktrees(wl.TOMBSTONE_INDEX)
    assert list(found) == [notice_mod._norm(str(wt))]
