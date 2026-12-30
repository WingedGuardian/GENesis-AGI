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
    "It sizes the change with "
    "`python3 scripts/pr_shape.py --diff-file <that saved diff> --expect '<totals>'`, where `<totals>` is what "
    "`gh pr view <N> --json additions,deletions,changedFiles` prints, so a download cut between two files is refused too.",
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
MERGE_ROUTE = (
    "for a PR whose branch is in a fork, save `gh pr diff <N>` to a file and run "
    "`python3 scripts/pr_shape.py --diff-file <file> --expect '<totals>'`, where `<totals>` is what `gh pr view <N> --json additions,deletions,changedFiles` prints)"
)
ARCHITECT_ROUTE = (
    "for an outside contributor's PR, never fetch its commits: save `gh pr diff <N>` to a file and run "
    "`python3 scripts/pr_shape.py --diff-file <file> --expect '<totals>'`, where `<totals>` is what `gh pr view <N> --json additions,deletions,changedFiles` prints)"
)
# In the outside-contributor sections every sentence that mentions fetching, checking
# out, cloning, pulling, a worktree, `git` or `gh` must be one of the sentences the
# skill keeps, copied here word for word. A list of banned spellings stays open (each
# review found another: git global options, a quoted program, other verbs, prose), so
# the rule is closed instead: a new or edited sentence of that kind fails until a
# person adds it here on purpose. A paraphrase with no trigger word still passes;
# the route pins above are the check for that.
TRIGGER = re.compile(
    r"fetch\w*|check\w*\s+(?:\S+\s+){0,3}?out\b|checkout|clon(?:e|es|ed|ing)\b|worktree"
    r"|check-out|FETCH_HEAD|\bpull\b|pull/|refs/|\bgit\b|\bgh\b|\bswitch\b|download|mirror"
    r"|\bcurl\b|\bwget\b",
    re.IGNORECASE,
)
# A sentence ends at `.`, `!` or `?` followed by space and a capital, a backtick, a
# bracket, a quote, an asterisk, a digit or a dash.
SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z`(\"*\[0-9-])")
ALLOWED = (
    "It never fetches the PR's commits into a local repository either: nothing it does needs them there.",
    'It confirms the expected head SHA with `gh pr view <N> --json headRefOid`, saves `gh pr diff <N>` to a file and reads that, and reads a whole file at that head with `gh api "repos/<owner>/<repo>/contents/<path>?ref=<head SHA>" -H "Accept: application/vnd.github.raw"` (the base repository serves the fork\'s commits; percent-encode the path, `#` as `%23`, or the `?ref=` is lost and the default branch\'s copy comes back).',
    "It sizes the change with `python3 scripts/pr_shape.py --diff-file <that saved diff> --expect '<totals>'`, where `<totals>` is what `gh pr view <N> --json additions,deletions,changedFiles` prints, so a download cut between two files is refused too.",
    'GitHub lets a maintainer change a fork branch only by `git push` ("allow edits by maintainers").',
    "Writes through the REST API (git-data commits and the contents endpoint) answer 404, because the maintainer account has read-only access to the fork.",
    "A push would mean checking out the fork's branch and committing on top of its unreviewed history on a maintainer host, which is not done (review reads the diff and files through the API, as the design pass does, and never fetches the PR's commits). #6108 records the measurement.",
    "**Read the diff as text.** Run `gh pr diff <N>` on its own and save it to a file under `~/.genesis/output/`.",
    "Do not pipe it into `git apply`, `git am` or `patch`.",
)
# Instructions the rule must refuse (each matches TRIGGER and is not allowed), and
# sentences it must not care about.
REFUSED = (
    "It may fetch the head.",
    "git fetch origin pull/123/head",
    "git show FETCH_HEAD:scripts/x.py",
    "git worktree add ../w FETCH_HEAD",
    "gh co 123",
    "gh pr checkout 123",
    "gh repo clone someone/genesis",
    "You must fetch the head before reading.",
    "git pull fork feature-branch",
    "git remote add fork https://example.invalid/fork.git",
    "git -C ../w fetch origin",
    "git --git-dir=x fetch origin",
    "git -c k=v fetch origin",
    "git --no-pager fetch",
    "git -C d --no-pager fetch",
    "git --git-dir x --work-tree y fetch",
    "git -p fetch",
    "git -C 'my dir' fetch",
    "'git' fetch",
    "GIT fetch",
    "git submodule update --init",
    "git cherry-pick abc",
    "gh -R o/r pr checkout 5",
    "gh repo fork --clone",
    "fetch the PR head into a worktree",
    "check the PR out",
    "pull the branch locally",
    "clone the fork",
    "download the branch",
    "a read-only fetch is fine",
    "It does not need to fetch the head.",
    "Check-out the PR branch.",
    "Cloning the fork is fine.",
    "Read the refs/pull/5/head ref.",
    "switch to the PR branch",
    "mirror the fork",
    "curl the patch",
    "wget the tarball",
)
UNTRIGGERED = ("Read the diff and the files at the head.", "Post one maintainer comment.")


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


def _trigger_sentences(text: str) -> list[str]:
    return [x for x in SENTENCE_END.split(text) if TRIGGER.search(x)]


def test_the_rule_refuses_each_instruction_and_ignores_plain_sentences():
    for text in REFUSED:
        assert TRIGGER.search(text), text
        assert text not in ALLOWED, text
    for text in UNTRIGGERED:
        assert not TRIGGER.search(text), text


def test_every_allowed_sentence_is_still_in_the_skill():
    """A stale allowlist entry would let its wording back in under an edit."""
    kept = {
        x for prefix in (OUTSIDE, TAKEOVER) for x in _trigger_sentences(_section(SKILL, prefix))
    }
    assert set(ALLOWED) == kept


def test_no_outside_pr_section_tells_a_reviewer_to_fetch_check_out_or_clone_it():
    for prefix in (OUTSIDE, TAKEOVER):
        new = [x for x in _trigger_sentences(_section(SKILL, prefix)) if x not in ALLOWED]
        assert not new, f"{prefix!r} has sentences no one has allowed: {new}"
