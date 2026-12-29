"""An outside contributor's PR is read without fetching its commits.

Every place the closing skill, or the reviewer agent it dispatches, works with an
outside contributor's PR reads it through GitHub instead of a local copy of its
commits: the diff saved from `gh pr diff`, whole files at the head through the
contents API, a later read's interdiff through the compare API, and the size from
`scripts/pr_shape.py --diff-file`. These tests pin that route in each place, and
check that the outside-contributor sections no longer tell a reviewer to fetch,
check out or clone the PR.

What no test here can do: fail on a new sentence elsewhere that tells a session to
fetch an outside PR's head. The fetches that stay are for PRs whose branch is in our
own repository (a build session's worktree, a Devin-built PR, our own PRs at the
merge step) or for a review an outside PR is exempt from.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.test_scripts.test_skill_rules_at_every_step import (
    body_of,
    headings,
    norm,
    section_end,
)

REPO = Path(__file__).resolve().parents[2]
SKILL = REPO / ".claude" / "skills" / "closing-session" / "SKILL.md"
ARCHITECT = REPO / ".claude" / "agents" / "genesis-architect.md"

OUTSIDE = "Outside contributors' PRs"
TAKEOVER = "Finishing a taken-over outside PR"
DELIVERY = "1a. Does this PR deliver?"
MERGE_GATE = "4. The merge gate"

READING_ROUTE = (
    "It never fetches the PR's commits into a local repository either: nothing it does needs them there.",
    "It confirms the expected head SHA with `gh pr view <N> --json headRefOid`, saves `gh pr diff <N>` to a file and reads that,",
    '`gh api "repos/<owner>/<repo>/contents/<path>?ref=<head SHA>" -H "Accept: application/vnd.github.raw"`',
    "percent-encode the path, `#` as `%23`,",
    "It sizes the change with `python3 scripts/pr_shape.py --diff-file <that saved diff>`.",
)
TAKEOVER_ROUTE = "(review reads the diff and files through the API, as the design pass does, and never fetches the PR's commits)"
DELIVERY_ROUTE = (
    "On a PR whose branch is in a fork, or when you cannot tell, fetch nothing: the base repository's compare API gives each head's own contribution.",
    "run `set -o pipefail; T=$(mktemp -d -p ~/tmp)`",
    'own() { gh api "repos/<owner>/<repo>/compare/<baseRefName>...${1}" -H "Accept: application/vnd.github.diff"',
    'then `if own <old-head> > "$T/old" && own <new-head> > "$T/new" && [ -s "$T/old" ] && [ -s "$T/new" ]; then diff "$T/old" "$T/new" && echo UNCHANGED; else echo READ-FAILED; fi`.',
    "Never compare these reads inside `<( )`, where two failed reads match.",
    "so re-read any binary the PR touches.",
    "If the fetch fails, or the compare prints anything but an interdiff or `UNCHANGED`, do a full re-read.",
)
MERGE_ROUTE = "for a PR whose branch is in a fork, save `gh pr diff <N>` to a file and run `python3 scripts/pr_shape.py --diff-file <file>`"
ARCHITECT_ROUTE = (
    "for an outside contributor's PR, never fetch its commits: save `gh pr diff <N>` to a file and run "
    "`python3 scripts/pr_shape.py --diff-file <file>`"
)
# In the outside-contributor sections: no fetch of the PR (any spelling short of
# saying it never happens), no git command that brings its commits here or reads
# them locally, and no checkout or clone.
BANNED = (
    re.compile(
        r"\b(?:may|can|could|should|will|must|shall|(?:need|needs|have|has)\s+to)\s+(?:`?git\s+)?fetch\b"
    ),
    re.compile(r"read-only fetch for review is allowed"),
    re.compile(r"pull/[^\s`]*/head"),
    re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?(?:fetch|show|worktree|clone|checkout|switch|pull)\b"),
    re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?remote\s+(?:add|update)\b"),
    re.compile(r"\bFETCH_HEAD\b"),
    re.compile(r"\bgh\s+(?:co|pr\s+checkout|repo\s+clone)\b"),
)
# Spellings the ban must catch, and sentences the skill keeps that it must not.
BANNED_HITS = (
    "It may fetch the head.",
    "it can fetch the head",
    "git fetch origin pull/123/head",
    "git fetch fork feature-branch",
    "git show FETCH_HEAD:scripts/x.py",
    "git worktree add ../w FETCH_HEAD",
    "gh co 123",
    "gh pr checkout 123",
    "gh repo clone someone/genesis",
    "You must fetch the head before reading.",
    "you need to fetch the head",
    "git diff FETCH_HEAD",
    "git log FETCH_HEAD",
    "git pull fork feature-branch",
    "git remote update",
    "git remote add fork https://example.invalid/fork.git",
    "git -C ../w fetch origin",
)
BANNED_MISSES = (
    "It never fetches the PR's commits into a local repository either",
    "never fetches the PR's commits",
    "fetch nothing",
)


def _section(path: Path, prefix: str) -> str:
    lines = body_of(path.read_text(encoding="utf-8")).split("\n")
    hs = headings(lines)
    found = [
        norm("\n".join(lines[hs[k][0] : section_end(hs, k, len(lines))]))
        for k in range(len(hs))
        if hs[k][2].startswith(prefix)
    ]
    assert len(found) == 1, f"{path.name}: {len(found)} sections start with {prefix!r}, expected 1"
    return found[0]


def _missing(text: str, needles) -> list[str]:
    return [n for n in needles if n not in text]


def test_the_outside_pr_reviewer_reads_through_the_api():
    assert not _missing(_section(SKILL, OUTSIDE), READING_ROUTE)


def test_the_takeover_section_reads_through_the_api():
    assert TAKEOVER_ROUTE in _section(SKILL, TAKEOVER)


def test_the_delivery_reads_later_rounds_compare_fork_heads_through_the_api():
    assert not _missing(_section(SKILL, DELIVERY), DELIVERY_ROUTE)


def test_the_merge_step_sizes_a_fork_pr_from_its_saved_diff():
    assert MERGE_ROUTE in _section(SKILL, MERGE_GATE)


def test_the_reviewer_agent_sizes_an_outside_pr_from_its_saved_diff():
    assert ARCHITECT_ROUTE in norm(ARCHITECT.read_text(encoding="utf-8"))


def test_the_ban_catches_each_spelling_and_spares_the_never_sentences():
    for text in BANNED_HITS:
        assert any(p.search(text) for p in BANNED), text
    for text in BANNED_MISSES:
        assert not any(p.search(text) for p in BANNED), text


def test_no_outside_pr_section_tells_a_reviewer_to_fetch_check_out_or_clone_it():
    for prefix in (OUTSIDE, TAKEOVER):
        text = _section(SKILL, prefix)
        hits = [p.pattern for p in BANNED if p.search(text)]
        assert not hits, f"{prefix!r} still says: {hits}"
