"""The label sync: creates only what the repository lacks, never edits a label."""

from __future__ import annotations

import subprocess
from pathlib import Path

from tests.conftest import private_module

_ROOT = Path(__file__).resolve().parents[2]
sync = private_module("sync_issue_labels_under_test", _ROOT / "scripts" / "sync_issue_labels.py")
labels = private_module("issue_labels_for_sync_test", _ROOT / "scripts" / "issue_labels.py")
ALL = [n for names in labels.load().values.values() for n in names] + list(
    sync.WORKFLOW_LABELS
)


class FakeGh:
    def __init__(self, have: list[str], *, list_rc=0, create_rc=0):
        self.have, self.list_rc, self.create_rc = have, list_rc, create_rc
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        if argv[1] == "api":
            out = "\n".join(self.have) + "\n"
            return subprocess.CompletedProcess(argv, self.list_rc, out, "boom")
        return subprocess.CompletedProcess(argv, self.create_rc, "", "no permission")


def _creates(gh):
    return [c[3] for c in gh.calls if c[1:3] == ["label", "create"]]


def test_the_listing_reads_every_page():
    gh = FakeGh([])
    sync.main(["--repo", "o/r", "--dry-run"], gh)
    listing = gh.calls[0]
    assert "--paginate" in listing and "repos/o/r/labels?per_page=100" in listing


def test_only_the_missing_labels_are_created_with_their_file_colours():
    gh = FakeGh([n for n in ALL if n != "kind:gap"] + ["bug"])
    assert sync.main(["--repo", "o/r"], gh) == 0
    assert _creates(gh) == ["kind:gap"]
    color, description = labels.load().defs["kind:gap"]
    create = next(c for c in gh.calls if c[1:3] == ["label", "create"])
    assert create == [
        "gh",
        "label",
        "create",
        "kind:gap",
        "--color",
        color,
        "--description",
        description,
        "--repo",
        "o/r",
    ]
    assert not [c for c in gh.calls if "--force" in c or "edit" in c or "delete" in c]


def test_names_match_case_insensitively():
    gh = FakeGh([n.upper() for n in ALL])
    assert sync.main(["--repo", "o/r"], gh) == 0
    assert _creates(gh) == []


def test_a_dry_run_creates_nothing(capsys):
    gh = FakeGh([])
    assert sync.main(["--repo", "o/r", "--dry-run"], gh) == 0
    assert _creates(gh) == []
    assert capsys.readouterr().out.count("dry run: would create") == len(ALL)


def test_without_repo_gh_resolves_it_from_the_directory():
    gh = FakeGh([])
    sync.main([], gh)
    assert "repos/{owner}/{repo}/labels?per_page=100" in gh.calls[0]
    assert all("--repo" not in c for c in gh.calls)


def test_a_failed_listing_creates_nothing_and_exits_1():
    gh = FakeGh([], list_rc=1)
    assert sync.main(["--repo", "o/r"], gh) == 1
    assert _creates(gh) == []


def test_a_failed_create_is_reported_and_the_rest_still_run(capsys):
    gh = FakeGh([], create_rc=1)
    assert sync.main(["--repo", "o/r"], gh) == 1
    assert len(_creates(gh)) == len(ALL)
    assert "could not create" in capsys.readouterr().err


def test_an_unreadable_label_file_exits_2(monkeypatch):
    monkeypatch.syspath_prepend(str(_ROOT / "scripts"))
    import issue_labels  # noqa: PLC0415 - the same module sync imports

    def broken(*_a, **_k):
        raise issue_labels.LabelConfigError("gone")

    monkeypatch.setattr(issue_labels, "load", broken)
    assert sync.main(["--repo", "o/r"], FakeGh([])) == 2


def test_a_missing_workflow_label_is_created_with_its_colours():
    gh = FakeGh([n for n in ALL if n != "maintainers-only"])
    assert sync.main(["--repo", "o/r"], gh) == 0
    assert _creates(gh) == ["maintainers-only"]
    create = next(c for c in gh.calls if c[1:3] == ["label", "create"])
    color, description = sync.WORKFLOW_LABELS["maintainers-only"]
    assert create[4:8] == ["--color", color, "--description", description]


def test_every_difficulty_the_filer_accepts_is_provisioned():
    """A fresh tracker must have every label the filer can emit (the
    maintainers-only default included), or the filing fails at gh."""
    fti = private_module("fti_for_sync_test", _ROOT / "scripts" / "file_tracker_issue.py")
    assert set(sync.WORKFLOW_LABELS) >= fti.DIFFICULTY_LABELS
    assert "design-decided" in sync.WORKFLOW_LABELS


def test_every_workflow_label_colour_is_six_hex_digits():
    import re

    for name, (color, _description) in sync.WORKFLOW_LABELS.items():
        assert re.fullmatch(r"[0-9a-fA-F]{6}", color), name
