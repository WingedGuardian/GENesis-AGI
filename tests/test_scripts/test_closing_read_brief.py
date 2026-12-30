"""A session's closing read of its own PR is independent because of its brief.

A session that opened a PR, or pushed commits to it, may have that PR's closing
delivery read and fallback leaks review made by a fresh-context subagent only
when the subagent's whole prompt is a fixed brief shipped in the repo, with the
PR number and repository filled in. The closing skill says so in the two places
a session reads it (step 1a and the leaks fallback), the build skill points at
the same rule, and the two brief files are what the prompt is copied from.

These tests keep the three in step: the briefs exist and take only the two
values, the skill names them where it describes each read, the sentences that
let a session brief the reader in its own words are gone, and the limit on the
session that opened a gate-fix or critical-lane PR is stated wherever the rule
is.

What no test here can do: fail on an arbitrary new sentence that contradicts the
rule. They pin the sentences that carry it, and the two old sentences by name.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CLOSING = REPO / ".claude" / "skills" / "closing-session"
SKILL = CLOSING / "SKILL.md"
BUILD_SKILL = REPO / ".claude" / "skills" / "build-session" / "SKILL.md"
BRIEFS = {
    "delivery read": CLOSING / "references" / "fixed-brief-delivery-read.md",
    "leaks review": CLOSING / "references" / "fixed-brief-leaks.md",
}
PLACEHOLDERS = {"{PR}", "{REPO}"}
PERMISSION = (
    "If this session opened the PR or pushed commits to it, a fresh-context subagent"
    " makes the closing read from the fixed brief alone"
)
LANE_LIMIT = (
    "on a gate-fix or critical-lane PR the session that opened it leaves the read to"
    " another session, never one it dispatches"
)
# What each brief quotes from the skill: a heading (written with its `#` marks)
# must be a line of the skill, anything else one of its bold leads.
QUOTED_TITLES = {
    "delivery read": {"### 1a. Does this PR deliver? Read it before you move it"},
    "leaks review": {
        "When the scheduled leaks review has not run",
        "What it reads",
        "What it checks",
    },
}
# Quoted text a brief tells its reader to write, which is no title of the skill.
OUTPUT_LINES = {
    "delivery read": {"A fresh-context subagent with a fixed brief made this read."},
    "leaks review": {"VERDICT: PASS", "VERDICT: FAIL"},
}


def _norm(text: str) -> str:
    return " ".join(text.split())


def _from(text: str, start: str) -> str:
    """The skill's text from the line holding `start` to the next heading."""
    lines = text.split("\n")
    first = next(i for i, line in enumerate(lines) if start in line)
    rest = lines[first + 1 :]
    end = next((i for i, line in enumerate(rest) if line.startswith("#")), len(rest))
    return _norm("\n".join(lines[first : first + 1 + end]))


def _skill() -> str:
    return SKILL.read_text(encoding="utf-8")


def _step_1a() -> str:
    return _from(_skill(), "### 1a. Does this PR deliver?")


def _leaks_fallback() -> str:
    return _from(_skill(), "**When the scheduled leaks review has not run**")


def test_each_brief_exists_and_takes_only_the_two_values():
    for name, path in BRIEFS.items():
        text = path.read_text(encoding="utf-8")
        found = set(re.findall(r"\{[^{}\n]*\}", text))
        assert found == PLACEHOLDERS, (
            f"the {name} brief ({path.relative_to(REPO)}) must take exactly"
            f" {sorted(PLACEHOLDERS)} and nothing else; it has {sorted(found)}. Anything"
            " else a session fills in is the session's own words reaching the reader"
        )
        other_forms = re.findall(r"<[A-Za-z_][^<>\n]*>|\$\{?[A-Za-z_]\w*", text)
        assert not other_forms, (
            f"the {name} brief has a value to fill in spelled another way: {other_forms}"
        )


def test_no_brief_names_an_install_or_a_repository():
    for name, path in BRIEFS.items():
        text = path.read_text(encoding="utf-8")
        for needle in ("/home/", "/Users/", "github.com"):
            assert needle not in text, f"the {name} brief holds {needle!r}"
        named = re.findall(r"--repo[ =]+(\S+)", text)
        assert all(value == "{REPO}" for value in named), (
            f"the {name} brief names a repository other than its placeholder: {named}"
        )
        prose = re.sub(r"`[^`\n]*`", " ", text)
        slugs = re.findall(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", prose)
        assert not slugs, (
            f"the {name} brief names something shaped like owner/name outside a"
            f" command or path: {slugs}"
        )


def test_every_title_a_brief_quotes_exists_in_the_skill():
    skill = _skill()
    skill_lines = set(skill.split("\n"))
    flat = _norm(skill)
    for name, path in BRIEFS.items():
        text = _norm(path.read_text(encoding="utf-8"))
        quoted = set(re.findall(r'"([^"]+)"', text)) - OUTPUT_LINES[name]
        assert quoted == QUOTED_TITLES[name], (
            f"the {name} brief quotes {sorted(quoted)}; this test knows"
            f" {sorted(QUOTED_TITLES[name])}"
        )
        for title in quoted:
            if title.startswith("#"):
                assert title in skill_lines, f"the skill has no heading line: {title}"
            else:
                assert f"**{title}**" in flat or f"**{title}:**" in flat, (
                    f"the skill has no bold lead: {title}"
                )


def test_the_delivery_brief_ends_the_read_with_its_label():
    text = _norm(BRIEFS["delivery read"].read_text(encoding="utf-8"))
    assert "A fresh-context subagent with a fixed brief made this read." in text
    assert "do not push, comment, edit code or post anything" in text


def test_the_delivery_brief_reads_one_recorded_head_and_reports_its_file():
    text = _norm(BRIEFS["delivery read"].read_text(encoding="utf-8"))
    record = "Before anything else, record the PR's head commit"
    for needle in (
        record,
        "That commit is the one you read; read no other.",
        "at the commit you recorded",
        "`~/.genesis/output/closing/reads/{REPO}/`",
        "replace a file of the same name",
        "the first 12 characters of the commit id you recorded",
        "Before you answer, read `headRefOid` again",
        "the intended, change and CodeRabbit values the procedure asks for",
        "the full commit id you read",
        "whether the PR's head has moved since you recorded it",
        "the path of the file you wrote (or that you could not write it)",
    ):
        assert needle in text, f"the delivery brief no longer says: {needle}"
    assert text.index(record) < text.index("Read `.claude/skills"), (
        "the delivery brief must record the head before it reads anything"
    )


def test_the_delivery_brief_never_runs_a_forks_code():
    text = _norm(BRIEFS["delivery read"].read_text(encoding="utf-8"))
    for needle in (
        "`gh pr view {PR} --repo {REPO} --json isCrossRepository`",
        "When it is, or when you cannot tell, never run the PR's code, tests or scripts",
    ):
        assert needle in text, f"the delivery brief no longer says: {needle}"


def test_the_leaks_brief_keeps_matched_values_out_of_its_answer():
    text = _norm(BRIEFS["leaks review"].read_text(encoding="utf-8"))
    assert (
        "Read-only: post nothing, edit nothing, and run none of the PR's code, tests or scripts."
        in text
    )
    assert "Do not write any matched private value in your answer" in text
    assert '"VERDICT: PASS" or "VERDICT: FAIL"' in text


def test_the_leaks_brief_points_at_the_skills_lists_and_reports_its_head():
    text = _norm(BRIEFS["leaks review"].read_text(encoding="utf-8"))
    for needle in (
        'every item of its "What it reads" and "What it checks" lists',
        "the full head commit id you read",
    ):
        assert needle in text, f"the leaks brief no longer says: {needle}"


def test_step_1a_names_the_delivery_brief_and_its_rules():
    section = _step_1a()
    for needle in (
        "Independence comes from the brief, not from which session reads",
        PERMISSION,
        ".claude/skills/closing-session/references/fixed-brief-delivery-read.md",
        "it is the subagent's whole prompt",
        "no list of findings you consider known or accepted",
        "never a fork of this session",
        "A dispatched session given your brief is no more independent",
        "On a PR this session opened or pushed commits to, a read made from any other"
        " prompt is your own read: post it as `--checker author-review`",
        "Post that subagent's verdict as it stands with `--checker other`, and say in"
        " the prose that a subagent made it from the fixed brief",
        LANE_LIMIT,
        "The lane limit binds only the session that opened the PR",
        "tell the owner the read is owed",
        "do not make the read",
        "Which lane a PR is in: the gate-fix rule in step 3, and the lane table in the"
        " Pre-Merge Gate (item 3(b))",
        "Compose from the body file the subagent reports",
        "when it reports that the head moved, or that it wrote no file, have the read made again",
        "On a self-attestable PR (step 4's list) the builder's own read still stands",
    ):
        assert needle in section, f"step 1a no longer says: {needle}"


def test_the_rule_is_in_the_block_a_compaction_keeps():
    block = _from(_skill(), "## Rules at every step")
    assert f"{PERMISSION}; {LANE_LIMIT}." in block


def test_freshness_first_exempts_the_fixed_brief_from_the_head_in_the_prompt():
    section = _from(_skill(), "### 0. Freshness first")
    assert (
        "(a fixed brief, of step 1a or of the fallback leaks review, takes no head: its"
        " reader finds the head itself and reports it)"
    ) in section


def test_the_leaks_fallback_names_the_leaks_brief_and_the_lane_limit():
    section = _leaks_fallback()
    for needle in (
        ".claude/skills/closing-session/references/fixed-brief-leaks.md",
        "for both passes this list requires",
        "adds nothing to it",
        "the lane limit on the session that opened the PR applies here too",
    ):
        assert needle in section, f"the leaks fallback no longer says: {needle}"


def test_the_sentences_that_let_a_session_brief_the_reader_are_gone():
    text = _norm(_skill())
    for gone in (
        "If this session built the PR, the read is done",
        "Prefer a session that did not author the PR",
    ):
        assert gone not in text, f"the closing skill still says: {gone}"


def test_the_build_skill_points_at_the_same_rule():
    text = _norm(BUILD_SKILL.read_text(encoding="utf-8"))
    start = text.index("only that independent read makes it ready.")
    paragraph = text[start : text.index("**Copy the plan's Change block", start)]
    for needle in (
        "leaves its PR's closing read and leaks review to the closing queue by default",
        "whose whole prompt is one of the fixed briefs",
        "with the PR number and repository filled in",
        "never briefs it in its own words",
        "on a gate-fix or critical-lane PR it opened, another session makes the read,"
        " never one it dispatches",
    ):
        assert needle in paragraph, f"the build skill no longer says: {needle}"


def test_an_authors_own_read_never_starts_an_incremental_read_or_carries():
    section = _step_1a()
    for needle in (
        "The whole diff on a first read, and on the first `checker=other` read.",
        "A read posted with `--checker author-review` is the builder's own: no"
        " `checker=other` read starts from its head or carries its verdict",
        "since the head the last `checker=other` read names",
        "every human comment since the last `checker=other` delivery read",
        "A delivery marker with `checker=author-review` in its header (the header"
        " line may follow an `(aside)` line) is the builder's own claim: take no"
        " verdict, DONE line, `Asked:` line or answered question from it.",
    ):
        assert needle in section, f"step 1a no longer says: {needle}"
    assert "every human comment since the last delivery read" not in section, (
        "step 4's comment window must start at the same `checker=other` read as"
        " sub-step 5's incremental read"
    )


def test_the_delivery_brief_fetches_a_tracker_row_basis_itself():
    text = _norm(BRIEFS["delivery read"].read_text(encoding="utf-8"))
    assert (
        "When the PR's basis is a `Ledger:` or `Follow-up:` row, read that row's text"
        " yourself by its id, read-only, from the install's database" in text
        and "`sqlite3 -readonly ~/genesis/data/genesis.db`" in text
        and "when you cannot read it, the verdict is UNCLEAR." in text
    ), "the delivery brief no longer tells the reader to fetch a tracker-row basis"
