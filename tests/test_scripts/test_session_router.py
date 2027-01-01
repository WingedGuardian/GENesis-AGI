"""One router decides a session's type; the session-type skills point to it instead
of typing a session by its task or by being loaded (spec-is-the-contract, PR 2)."""

from pathlib import Path

SKILLS = Path(__file__).resolve().parents[2] / ".claude" / "skills"
ROUTER = SKILLS / "genesis-development" / "SKILL.md"


def test_build_work_ends_at_handoff_even_in_a_multi_purpose_session():
    root = SKILLS.parents[1]
    for path in (
        root / "AGENTS.md", root / "CLAUDE.md", root / "GEMINI.md",
        SKILLS / "build-session" / "SKILL.md",
        root / ".agents/skills/genesis-external-client/SKILL.md",
    ):
        text = " ".join(path.read_text(encoding="utf-8").split())
        assert "Build, rebuilder and multi-purpose" in text, path
        assert "author handoff" in text, path
        assert "When a session is finished" in text, path


def test_dependency_routes_precede_any_merge_work():
    text = " ".join(ROUTER.read_text(encoding="utf-8").split())
    rule = text.split("**When a session is finished**", 1)[1].split("**A subagent**", 1)[0]
    assert "every PR it owes is open | never" not in rule
    assert "asks the owner once which" not in rule
    assert rule.count("only the dependency exception below") == 2
    assert 'A status question or acknowledgment ("ok", "continue", "do it")' in rule
    steps = [
        "continue the next planned item",
        "against main",
        "isolated",
        "scripts/deploy_candidates add",
        "a branch on that skill's never-run list never goes on it",
        "A branch that changes a hook goes on only with the owner's yes",
        "Dependency exception",
        "why neither stacking nor safe local execution works",
        "Get owner direction before proceeding",
        "only that PR",
        "separate merge authorization",
    ]
    positions = [rule.index(step) for step in steps]
    assert positions == sorted(positions)


def test_commit_guide_hands_off_before_review_and_merge_commands():
    path = ROUTER.parent / "references/commit-path.md"
    guide = path.read_text(encoding="utf-8")
    build, boundary, closing = guide.partition("**Closing work only")
    assert boundary and "gh pr create" in build
    assert "after EVERY subsequent push" not in guide
    for command in ("@codex review", "gh pr merge"):
        assert command not in build and command in closing


def test_board_builder_retains_its_opening_request_and_hard_stop():
    prompt = (SKILLS.parents[1] / "config/BUILDER_PROMPT.md").read_text()
    assert "followed by one `@codex review` comment" in prompt
    assert "Never merge." in prompt
    rule = " ".join(ROUTER.read_text().split())
    assert "Board builders still make one opening review request and never merge" in rule


def test_router_asks_for_an_unnamed_type_and_names_one_type_per_session():
    text = " ".join(ROUTER.read_text(encoding="utf-8").split())
    assert "none fits" not in text
    assert "load both, in order" not in text
    # Owner ruling 2026-12-21: an unnamed type is asked for, no longer defaulted.
    assert "leaves it a **spec session**, the default" not in text
    assert "leaves the type unnamed: the session **asks the owner which type it is**" in text
    # Owner ruling 2026-12-21, later: the session works as multi-purpose meanwhile.
    assert "edits no file in the repo" not in text
    assert "works as a **multi-purpose** session until the owner answers" in text
    assert "writing `Multi-purpose: (type pending)` at the start of its mission line" in text
    assert "still says `(type pending)` asks again after a compaction or resume" in text
    # A pending or owner-named multi-purpose session is not re-typed by the skip list.
    assert "makes a spec session a build session once it has said which entry applies" in text
    assert "stays multi-purpose and applies `build-session`'s skip-list rule" in text
    # The answer re-types a session even after it edited the repo.
    assert "unless the owner has since named another" in text
    assert "The answer re-types the session from then on" in text
    assert "only the owner names it, with one exception" in text
    assert "never a default" not in text
    assert "in plain text where the client has no question tool" in text
    assert "make the session a build session (which also answers the type question)" in text
    assert "dispatcher's prompt and never asks for one" in text
    assert "names a task, not a type" in text
    assert "A session writes its type as the first word of its mission line" in text
    assert "an earlier type keeps and records that type" in text
    assert "mission line records the type in its work handoff" in text
    assert "a type word counts only when it names the session" in text
    assert "without `GENESIS_SESSION_SUPERVISED=1`" in text
    assert "`GENESIS_BUILDER_KEY`" in text
    assert "A closing or validating session, foreground or dispatched" in text
    assert '("close out the open PRs") names a closing session' in text
    assert '("validate the merged PRs") names a validating session' in text
    assert "has no session type: it stays universal" in text
    assert "A board builder plans first and asks the owner to approve its plan" in text


def test_the_owners_words_outrank_a_handoff_which_outranks_a_spec():
    text = " ".join(ROUTER.read_text(encoding="utf-8").split())
    order = (
        "takes its type from, in this order: the owner's words naming a type",
        "a handoff file's `For: <type> session` line;",
        "a handed-over spec whose frontmatter status counts as approved",
    )
    at = [text.find(part) for part in order]
    assert -1 not in at, order[at.index(-1)]
    assert at == sorted(at)


def test_a_saved_issue_is_not_checked_for_spec_sections():
    router = " ".join(ROUTER.read_text(encoding="utf-8").split())
    assert "`~/.genesis/output/specs/issue-<N>.md`" in router
    analyze = SKILLS / "spec-session" / "references" / "spec-analyze.md"
    text = " ".join(analyze.read_text(encoding="utf-8").split())
    assert (
        "A saved issue (`issue-<N>.md`) is not checked by this pass: its contract is the nine premise items."
        in text
    )


def test_skip_list_counts_with_pr_shape_and_claude_md_points_to_it():
    repo = SKILLS.parents[1]
    skill = " ".join((SKILLS / "spec-session" / "SKILL.md").read_text(encoding="utf-8").split())
    assert (
        "a change of 10 or fewer counted lines, as `python3 scripts/pr_shape.py --base <base>` counts them"
        in skill
    )
    assert (
        "checks it again after its commit and before any push, and a change over 10 lines stops there,"
        " with the commit unpushed, and goes to the owner." in skill
    )
    assert "except for the 10-line entry (checked after its commit, above)" in skill
    claude = " ".join((repo / "CLAUDE.md").read_text(encoding="utf-8").split())
    assert "write no code unless the change is on the spec skill's skip list" in claude
    assert "**asks the owner which type it is**" in claude
    assert "works as a multi-purpose session until the owner answers" in claude
    assert "edits no file in the repo" not in claude


def test_board_builder_prompt_plans_before_building():
    prompt = (SKILLS.parents[1] / "config" / "BUILDER_PROMPT.md").read_text(encoding="utf-8")
    assert "not for a plan" in prompt
    assert "Before your first edit, show the owner the plan" in prompt


def test_sibling_skills_defer_to_the_router():
    stale = {
        "build-session/SKILL.md": "Loading this skill makes you a **build session**",
        "closing-session/SKILL.md": "you are a build session — load `build-session` instead",
        "validating-merges/SKILL.md": 'If the job is "make the change", you are a build session',
    }
    for rel, sentence in stale.items():
        text = (SKILLS / rel).read_text(encoding="utf-8")
        assert sentence not in text, rel
        assert "Which session are you?" in text, rel
