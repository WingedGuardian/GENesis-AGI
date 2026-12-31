"""A fork PR's code never runs on a maintainer's machine before it merges.

The closing skill states the rule in its sections on outside contributors. These
tests pin it in the general sentences that tell a session to run things too:

- step 1a, where an unverifiable behaviour point is settled by reading, and by
  running only a PR whose branch is in this repository;
- "0. Freshness first", whose rule that tests run from the PR's branch ends with
  the fork exception: never run, never checked out, read from its diff;
- CLAUDE.md's Rules, which every session loads, whatever its type, and which
  also covers an outside tool under evaluation (run only on the owner's yes);
- the evaluate skill, which reads a candidate and never runs it, a hands-on
  trial being for a session the owner attends, after asking them.

Each place says "code, tests and scripts", and the section CLAUDE.md points at
must still exist and still say its reviewer never runs them.

What no test here can do: fail on a new sentence elsewhere that invites running
a PR's code. They pin the sentences that carry the rule, and the old step 1a
wording by name.
"""

from __future__ import annotations

from pathlib import Path

from tests.test_scripts.test_skill_rules_at_every_step import (
    body_of,
    headings,
    norm,
    section_end,
)

REPO = Path(__file__).resolve().parents[2]
SKILL = REPO / ".claude" / "skills" / "closing-session" / "SKILL.md"
CLAUDE_MD = REPO / "CLAUDE.md"

STEP_1A = "1a. Does this PR deliver?"
FRESHNESS = "0. Freshness first"
OUTSIDE = "Outside contributors' PRs"
TAKEOVER = "Finishing a taken-over outside PR"

STEP_1A_RULES = (
    "an UNVERIFIABLE behaviour point is settled by reading it, or by running it"
    " when the PR's branch is in this repository",
    "(`gh pr view <N> --repo <owner/repo> --json isCrossRepository` prints false)",
    "A fork PR's code, tests and scripts are never run here before it merges,"
    " by you or by a reader you brief",
    "when you cannot tell whether the branch is in a fork, treat it as one",
    '("Outside contributors\' PRs", step 2)',
)
OLD_STEP_1A = "is settled by reading or running it"
# The fork exception closes the TESTS bullet, after the span the always-loaded
# block quotes, so that quote still matches word for word.
FRESHNESS_RULE = (
    "verifying a finding means reading the code the finding is about. A fork PR is"
    " the exception: its code, tests and scripts never run here before it merges,"
    " and its branch is not checked out (a checked-out branch can run its code"
    " without anyone asking it to). Read its diff"
    " (`gh pr diff <N> --repo <owner/repo>`, saved to a file) and its CI instead"
    ' ("Outside contributors\' PRs", step 2, which names the one exception).'
)
CLAUDE_RULES = (
    "- **A fork PR's code never runs on a maintainer's machine before it merges.**",
    "Its code, tests and scripts are read, never run, by a session or by any agent"
    " it briefs: static review and the PR's own CI only.",
    'The one exception and the detail: closing-session skill, "Outside contributors\' PRs".',
    "Running an outside tool you are evaluating (installing its package, running its CLI)"
    " also runs someone else's code here: say so, and get the owner's yes for that run"
    " first; until then, and always in a session with no owner present, evaluate it"
    " from its source and docs.",
)
EVALUATE = REPO / "src" / "genesis" / "skills" / "evaluate" / "SKILL.md"
# The evaluate skill is research: it reads a candidate and never runs it, and a
# hands-on trial needs the owner present and asked (owner, 2026-12-28).
EVALUATE_RULES = (
    "Evaluation is research: read its source, docs and issues, and never run it.",
    "A hands-on trial runs someone else's code here, so it happens only in a session"
    " the owner attends, after asking them (CLAUDE.md, Rules); a session with no owner"
    " present never runs one.",
)
OLD_EVALUATE = "prefer a bounded trial of a mature external implementation"
REVIEWER_NEVER_RUNS = "the reviewer never runs the PR's code, tests or scripts"


def _sections(path: Path, prefix: str) -> list[str]:
    """Every section of `path` whose heading text starts with `prefix`, as normalised text."""
    lines = body_of(path.read_text(encoding="utf-8")).split("\n")
    hs = headings(lines)
    return [
        norm("\n".join(lines[hs[k][0] : section_end(hs, k, len(lines))]))
        for k in range(len(hs))
        if hs[k][2].startswith(prefix)
    ]


def _section(path: Path, prefix: str) -> str:
    found = _sections(path, prefix)
    assert len(found) == 1, f"{path.name}: {len(found)} sections start with {prefix!r}, expected 1"
    return found[0]


def test_step_1a_runs_only_a_branch_in_this_repository() -> None:
    text = _section(SKILL, STEP_1A)
    missing = [rule for rule in STEP_1A_RULES if rule not in text]
    assert not missing, f"step 1a lacks: {missing}"


def test_the_old_step_1a_wording_is_gone() -> None:
    assert OLD_STEP_1A not in norm(SKILL.read_text(encoding="utf-8"))


def test_the_tests_rule_carries_the_fork_exception() -> None:
    assert FRESHNESS_RULE in _section(SKILL, FRESHNESS)


def test_claude_md_states_the_rule_among_its_rules() -> None:
    text = _section(CLAUDE_MD, "Rules")
    missing = [rule for rule in CLAUDE_RULES if rule not in text]
    assert not missing, f"CLAUDE.md's Rules lack: {missing}"


def test_the_section_claude_md_points_at_says_the_reviewer_never_runs_it() -> None:
    outside = _section(SKILL, OUTSIDE)
    assert "2. **Reviewer.**" in outside
    assert REVIEWER_NEVER_RUNS in outside
    assert _sections(SKILL, TAKEOVER), f"the one exception ({TAKEOVER!r}) is gone"


def test_evaluate_reads_a_candidate_and_never_runs_it() -> None:
    text = norm(EVALUATE.read_text(encoding="utf-8"))
    missing = [rule for rule in EVALUATE_RULES if rule not in text]
    assert not missing, f"the evaluate skill lacks: {missing}"
    assert OLD_EVALUATE not in text
