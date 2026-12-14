#!/usr/bin/env python3
"""Create every label in ``config/issue_labels.yaml``, and every label in
``WORKFLOW_LABELS`` (the difficulty values the filers emit, and
``design-decided``), that the repository lacks.

The required-label rule (``scripts/issue_labels.py``) makes every issue carry one
``kind:``, ``area:``, ``source:`` and ``priority:`` label, and ``gh issue create``
fails on a label the repository does not have. Run this once on a repository, and
again after adding a value to the file.

It reads the repository's labels through ``gh api --paginate`` (every page, so a
missing label is never inferred from a short first page), compares names
case-insensitively as GitHub does, and creates only the missing ones. It never
edits or deletes a label: a colour or description changed on GitHub stays as the
owner set it.

Usage:
    sync_issue_labels.py [--repo OWNER/NAME] [--dry-run]

Without ``--repo``, gh resolves the repository from the current directory.

Exit codes: 0 every label exists (or was created; a dry run lists them) · 1 a read
or a create failed · 2 the label file could not be read.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False)


def existing_labels(repo: str | None, run: Runner = _run) -> set[str] | None:
    """The repository's label names, casefolded, or None when they cannot be read."""
    target = repo or "{owner}/{repo}"
    out = run(
        ["gh", "api", "--paginate", f"repos/{target}/labels?per_page=100", "--jq", ".[].name"]
    )
    if out.returncode != 0:
        print(
            f"sync_issue_labels: could not list labels: {out.stderr.strip()[:300]}", file=sys.stderr
        )
        return None
    return {line.strip().casefold() for line in out.stdout.splitlines() if line.strip()}


#: The labels the filing paths emit beyond the four axes: every difficulty value
#: ``scripts/file_tracker_issue.py`` accepts, and ``design-decided``, which the
#: premise gate reads. Without them a fresh tracker refuses a filing at `gh` (the
#: ``maintainers-only`` default included). Name -> (colour, description), as this
#: repository spells them. Pinned to the filer's set by a test.
WORKFLOW_LABELS: dict[str, tuple[str, str]] = {
    "good first issue": ("7057ff", "Good for newcomers"),
    "help wanted": ("008672", "Extra attention is needed"),
    "first-timers-only": (
        "5319e7",
        "Reserved for a first-time contributor — please leave it for a newcomer",
    ),
    "needs-genesis-instance": (
        "0e8a16",
        "Deeper contribution — needs a running Genesis instance to tackle",
    ),
    "maintainers-only": (
        "BFD4F2",
        "Not open to outside contributors yet: the fix or design still needs a maintainer decision",
    ),
    "design-decided": (
        "0e8a16",
        "A maintainer decided this design; an invitation may stand on a "
        "gap/hardening/tracking issue",
    ),
}


def sync(repo: str | None, *, dry_run: bool, run: Runner = _run) -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import issue_labels  # noqa: PLC0415

    try:
        axes = issue_labels.load()
    except issue_labels.LabelConfigError as exc:
        print(f"sync_issue_labels: {exc}", file=sys.stderr)
        return 2
    have = existing_labels(repo, run)
    if have is None:
        return 1
    defs = {**axes.defs, **WORKFLOW_LABELS}
    wanted = [n for names in axes.values.values() for n in names] + list(WORKFLOW_LABELS)
    missing = [n for n in wanted if n.casefold() not in have]
    if not missing:
        print("sync_issue_labels: every required label exists")
        return 0
    worst = 0
    for name in missing:
        if dry_run:
            print(f"dry run: would create {name}")
            continue
        color, description = defs[name]
        argv = ["gh", "label", "create", name, "--color", color, "--description", description]
        if repo:
            argv += ["--repo", repo]
        out = run(argv)
        if out.returncode == 0:
            print(f"created {name}")
        else:
            worst = 1
            print(
                f"sync_issue_labels: could not create {name}: {out.stderr.strip()[:300]}",
                file=sys.stderr,
            )
    return worst


def main(argv: Sequence[str] | None = None, run: Runner = _run) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", help="OWNER/NAME (default: the current directory's repository)")
    ap.add_argument("--dry-run", action="store_true", help="list what would be created")
    args = ap.parse_args(argv)
    return sync(args.repo, dry_run=args.dry_run, run=run)


if __name__ == "__main__":
    sys.exit(main())
