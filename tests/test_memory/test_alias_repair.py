"""Tests for the alias-text repair planner (memory/alias_repair.py).

Every stored text below is produced by running the OLD rule
(``legacy_normalize_content``) over an original, so each case is a garble the
old rule really makes. The counterexamples are the architect review's (S1).
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from genesis.memory.alias_repair import (
    EXTERNAL_SLUGS,
    FIX_MIGRATION,
    FIX_MIGRATION_PATH,
    GitReadError,
    ReferenceSet,
    Row,
    fix_cutoff,
    install_references,
    plan_row,
    read_source_messages,
    repo_source_tokens,
    source_index,
    source_tokens,
)
from genesis.memory.entity_resolution import legacy_normalize_content

ALIASES = {"CC": "Claude Code", "claude-code": "Claude Code"}
CUTOFF = datetime(2025, 11, 7, 23, 23, 38, tzinfo=UTC)
BEFORE = "2025-10-26T18:42:37+00:00"
INSTALL = ReferenceSet(
    [
        *EXTERNAL_SLUGS,
        "src",
        "src/genesis",
        "src/genesis/cc",
        "src/genesis/cc/x.py",
        "scripts",
        "scripts/cc-slot.sh",
        ".genesis",
        ".genesis/cc-tmp",
        ".genesis/cc-12",
    ]
)


def _garble(text: str, aliases: dict[str, str] = ALIASES) -> str:
    return legacy_normalize_content(text, aliases)


def _no_transcript(_path: str, _lines: tuple[int, int]) -> str | None:
    raise AssertionError("no transcript should be read")


def _transcript(text: str):
    return lambda _path, _lines: text


def _plan(
    original: str,
    *,
    refs: ReferenceSet = INSTALL,
    transcript: str | None = None,
    knowledge: str | None = None,
    source: list[str] | None = None,
    veto: list[str] | None = None,
    aliases: dict[str, str] = ALIASES,
):
    row = Row(
        id="m1",
        store="episodic_memory",
        content=_garble(original, aliases),
        transcript_path="/t.jsonl" if transcript is not None else None,
        line_range=(0, 9) if transcript is not None else None,
        knowledge_text=knowledge,
        created_at=BEFORE,
    )
    reader = _transcript(transcript) if transcript is not None else _no_transcript
    return plan_row(
        row,
        aliases=aliases,
        references=refs,
        read_transcript=reader,
        source=source_index(source or []),
        veto=source_index(veto or []),
        cutoff=CUTOFF,
    )


def _new(original: str, **kw) -> str:
    plan = _plan(original, **kw)
    return _garble(original, kw.get("aliases", ALIASES)) if plan is None else plan.new


def _only(plan):
    assert plan is not None
    (decision,) = plan.decisions
    return decision


# ── S1 counterexamples ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "original",
    [
        "we weighed Claude Code/Codex for this",
        "a Claude Code-native hook",
        "the Claude Code-related bits",
        "Claude Code/Node pin",
    ],
)
def test_prose_with_slash_or_hyphen_is_untouched(original):
    plan = _plan(original)
    assert plan is None or plan.new == plan.row.content
    assert _new(original) == original


def test_plain_prose_is_never_a_candidate():
    assert _plan("Claude Code is the CLI. Claude Code: notes") is None


def test_mcp_slash_untouched_unless_proven():
    assert _only(_plan("MCP/cc tools")).reason == "prose"
    assert _new("MCP/cc tools", transcript="the MCP/cc tools") == "MCP/cc tools"


def test_guide_agent_restored_only_with_proof():
    assert _only(_plan("the claude-code-guide agent")).restored is None
    decision = _only(
        _plan("the claude-code-guide agent", knowledge="use the claude-code-guide subagent")
    )
    assert (decision.restored, decision.tier) == ("claude-code-guide", "knowledge_unit")


def test_codex_plugin_name_needs_its_own_proof():
    assert _new("openai/codex-plugin-cc") == _garble("openai/codex-plugin-cc")
    assert (
        _new("openai/codex-plugin-cc", transcript="see openai/codex-plugin-cc")
        == "openai/codex-plugin-cc"
    )


@pytest.mark.parametrize("original", ["attach to cc-run1 now", "attach to ~/.genesis/cc-1 now"])
def test_cc_1_never_matches_inside_cc_12(original):
    plan = _plan(original, transcript="see cc-run12 or x/cc-12", source=["cc-run12", "x/cc-12"])
    assert _only(plan).restored is None
    assert plan.new == plan.row.content


def test_case_comes_from_the_proving_source():
    assert _new("the cc-session scheduler", transcript="cc-session") == "the cc-session scheduler"
    refs = ReferenceSet(["docs/CC-guide.md"])
    assert _new("see docs/CC-guide.md", refs=refs) == "see docs/CC-guide.md"


# Owner ruling c55b3dde: ANY all-capitals CC proof from text (knowledge unit,
# transcript, or tracked source text) is prose, whatever the token's shape.
@pytest.mark.parametrize("word", ["CC-payload-cwd", "periodic-CC-consumer", "CC/MCP-driven"])
@pytest.mark.parametrize("where", ["transcript", "knowledge", "source"])
def test_all_capitals_text_proof_is_prose(word, where):
    sources = {where: f"we said {word} here"} if where != "source" else {"source": [word]}
    plan = _plan(f"a {word} b", refs=ReferenceSet([]), **sources)
    assert (_only(plan).restored, _only(plan).reason) == (None, "prose")


# ── source-token tier (tracked source text) ─────────────────────────────


def test_source_tier_proves_an_event_name():
    decision = _only(
        _plan("emit cc.invocation_failed", refs=ReferenceSet([]), source=["cc.invocation_failed"])
    )
    assert (decision.restored, decision.tier) == ("cc.invocation_failed", "source")


def test_source_tier_ranks_below_the_reference_set():
    plan = _plan("x/cc-kit", refs=ReferenceSet(["x/cc-kit"]), source=["x/claude-code-kit"])
    assert (_only(plan).restored, _only(plan).tier) == ("x/cc-kit", "reference")


def test_repo_source_tokens_skip_tests_and_the_repair_itself(tmp_path):
    repo = tmp_path / "repo"
    files = {
        "src/a.py": "emit('cc.invocation_failed'); success-x acc-1 see cc-node-lockstep.",
        "docs/b.md": "the anthropics/claude-code/releases page",
        "tests/test_a.py": "cc-fixture-only",
        "src/genesis/memory/alias_repair.py": "cc-self-proof",
        "scripts/alias_text_repair_dry_run.py": "cc-dry-proof",
    }
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text + "\n")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "x"], check=True)

    tokens = set(repo_source_tokens(repo, ALIASES))
    assert {"cc.invocation_failed", "cc-node-lockstep", "anthropics/claude-code/releases"} <= tokens
    assert not tokens & {"cc-fixture-only", "cc-self-proof", "cc-dry-proof", "success-x", "acc-1"}


# ── slot names (scripts/cc-slot.sh names tmux sessions cc-N) ────────────


def _git_repo(root: Path, files: dict[str, bytes]) -> Path:
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "x"], check=True)
    return root


def test_source_skips_files_that_discuss_the_alias_rule(tmp_path):
    repo = _git_repo(
        tmp_path / "r",
        {
            "src/m/entity_resolution.py": b"# normalize_content keeps cc.py and cc:quota\n",
            "changelog.d/x.md": b"~/.genesis/cc-tmp became ~/.genesis/Claude Code-tmp\n",
            "src/ok.py": b"emit('cc-real-token')\n",
        },
    )
    tokens = set(repo_source_tokens(repo, ALIASES))
    assert "cc-real-token" in tokens
    assert not tokens & {"cc.py", "cc:quota", "~/.genesis/cc-tmp"}
    vetoes = set(repo_source_tokens(repo, ALIASES, about_rule=True))
    assert {"cc.py", "cc:quota", "~/.genesis/cc-tmp"} <= vetoes
    assert "cc-real-token" not in vetoes


def test_excluded_paths_are_matched_literally(tmp_path):
    repo = _git_repo(
        tmp_path / "r",
        {"docs/a[1].md": b"normalize_content shows cc-globby\n", "docs/a1.md": b"cc-plain-x\n"},
    )
    tokens = set(repo_source_tokens(repo, ALIASES))
    assert "cc-globby" not in tokens and "cc-plain-x" in tokens


# Re-review R-2: files about the alias rule never PROVE a token, but they still
# count against one, as the whole tree did before they were set aside.
def test_rule_file_spelling_also_stops_the_slot_rule():
    assert _only(_plan("attach cc-7 now", refs=ReferenceSet([]))).tier == "slot"
    decision = _only(_plan("attach cc-7 now", refs=ReferenceSet([]), veto=["cc-7"]))
    assert (decision.restored, decision.reason) == (None, "unproven")


def test_rule_files_veto_but_never_prove():
    plan = _plan(
        "the cc-sessions tab", refs=ReferenceSet([]), source=["cc-sessions"], veto=["CC-sessions"]
    )
    assert _only(plan).reason == "ambiguous"
    for word in ("cc.py", "cc:quota"):
        plan = _plan(f"see {word} here", refs=ReferenceSet([]), veto=[word])
        assert (_only(plan).restored, _only(plan).reason) == (None, "unproven")
    plan = _plan("a CC-x token", refs=ReferenceSet([]), veto=["CC-x"])
    assert _only(plan).reason == "prose"
    plan = _plan(
        "the cc-sessions tab", refs=ReferenceSet([]), source=["cc-sessions"], veto=["cc-sessions"]
    )
    assert _only(plan).restored == "cc-sessions"


def test_source_reads_the_committed_tree_not_the_working_copy(tmp_path):
    repo = _git_repo(tmp_path / "r", {"src/a.py": b"cc-committed-x\n"})
    (repo / "src" / "a.py").write_text("cc-committed-x cc-uncommitted-y\n")
    (repo / "src" / "b.py").write_text("cc-untracked-z\n")
    assert repo_source_tokens(repo, ALIASES) == ["cc-committed-x"]


def test_git_failure_raises_and_no_match_is_empty(tmp_path):
    with pytest.raises(GitReadError):
        install_references(tmp_path / "not-a-repo", [])
    with pytest.raises(GitReadError):
        repo_source_tokens(tmp_path / "not-a-repo", ALIASES)
    assert (
        repo_source_tokens(_git_repo(tmp_path / "r", {"a.txt": b"nothing here\n"}), ALIASES) == []
    )


def test_undecodable_paths_and_text_do_not_break_the_read(tmp_path):
    repo = _git_repo(
        tmp_path / "r",
        {
            "notes/caf\udce9-cc-x.txt": b"see cc-latin\xe9 and cc-ok-token\n",
            "src/genesis/cc/y.py": b"",
        },
    )
    assert "src/genesis/cc/y.py" in install_references(repo, [])
    assert "cc-ok-token" in repo_source_tokens(repo, ALIASES)


def test_source_tier_uses_exact_segments_only():
    plan = _plan("see github.com/acme/cc/tools/x", refs=ReferenceSet([]), source=["cc/tools"])
    assert _only(plan).restored is None
    plan = _plan("see cc/tools now", refs=ReferenceSet([]), source=["cc/tools"])
    assert _only(plan).restored == "cc/tools"


@pytest.mark.parametrize("suffix", [":469", ":12:4", ":619-702"])
def test_line_suffix_is_kept_out_of_the_match(suffix):
    plan = _plan(f"edit src/genesis/cc/x.py{suffix} now")
    assert _only(plan).restored == "src/genesis/cc/x.py"
    assert plan.new == f"edit src/genesis/cc/x.py{suffix} now"
    plan = _plan(
        "see src/genesis/cc/y.py",
        refs=ReferenceSet([]),
        source=source_tokens(f"at src/genesis/cc/y.py{suffix}."),
    )
    assert _only(plan).restored == "src/genesis/cc/y.py"


@pytest.mark.parametrize(
    ("original", "transcript"),
    [
        ("in ~/.genesis/cc-tmp/cc-9 now", "~/.genesis/cc-tmp/cc-9"),
        ("slots cc-1..cc-9 free", "cc-1..cc-9"),
    ],
)
def test_two_occurrences_in_one_token_are_planned_together(original, transcript):
    plan = _plan(original, refs=ReferenceSet([]), transcript=transcript)
    decision = _only(plan)
    assert (decision.restored, decision.spelling) == (transcript, ("cc", "cc"))
    assert plan.new == original


def test_proof_tiers_outrank_the_slot_rule():
    decision = _only(
        _plan("ran claude-code-2 today", refs=ReferenceSet([]), transcript="claude-code-2")
    )
    assert (decision.restored, decision.tier) == ("claude-code-2", "transcript")


def test_slot_rule_is_bounded_to_two_digits():
    assert _only(_plan("see cc-5479 here", refs=ReferenceSet([]))).restored is None


@pytest.mark.parametrize("original", ["attach cc-6 now", "attach CC-12 now"])
def test_whole_slot_token_is_restored_lowercase(original):
    decision = _only(_plan(original, refs=ReferenceSet([])))
    assert (decision.restored, decision.tier) == (original.split()[1].lower(), "slot")


@pytest.mark.parametrize("original", ["attach cc-6x now", "attach cc-6-old now", "at ~/x/cc-6 now"])
def test_slot_rule_never_matches_part_of_a_token(original):
    decision = _only(_plan(original, refs=ReferenceSet([])))
    assert decision.tier != "slot"


# Owner ruling: leave prose alone. A prose-shaped token whose message-text proof
# is an all-capitals word (CC-native) stays as stored.
@pytest.mark.parametrize(
    ("original", "where"),
    [
        ("a CC-native hook", "transcript"),
        ("the CC-session scheduler", "transcript"),
        ("pin CC/Node now", "transcript"),
        ("a CC-native hook", "knowledge"),
    ],
)
def test_prose_word_is_left_even_when_a_source_shows_it(original, where):
    word = original.split()[1]
    plan = _plan(original, **{where: f"we said {word} here"})
    assert (_only(plan).restored, _only(plan).reason) == (None, "prose")
    assert plan.new == plan.row.content


def test_hyphenated_identifier_spelling_is_restored():
    decision = _only(_plan("a non-Claude-Code tool", knowledge="any non-Claude-Code tool"))
    assert (decision.restored, decision.tier) == ("non-Claude-Code", "knowledge_unit")


def test_two_casings_in_one_source_are_ambiguous():
    plan = _plan("a cc-session x", transcript="cc-session and CC-session")
    assert _only(plan).reason == "ambiguous"


def test_anthropics_token_restored_as_claude_code():
    original = "see https://github.com/anthropics/claude-code/releases now"
    decision = _only(_plan(original))
    assert (decision.restored, decision.tier) == (
        "https://github.com/anthropics/claude-code/releases",
        "reference",
    )
    assert _new(original) == original


def test_repo_file_restored_as_cc():
    assert _new("edit src/genesis/cc/x.py today") == "edit src/genesis/cc/x.py today"


def test_install_prefix_inside_a_longer_path():
    original = "under /srv/app/.genesis/cc-tmp/claude-1000/abc."
    assert _new(original) == original


def test_bare_script_stem_and_trailing_period():
    assert _new("run cc-slot to attach") == "run cc-slot to attach"
    assert _new("cleared ~/.genesis/cc-tmp.") == "cleared ~/.genesis/cc-tmp."


def test_token_proven_as_both_spellings_is_ambiguous():
    refs = ReferenceSet(["tools/cc-kit", "tools/claude-code-kit"])
    assert _only(_plan("tools/cc-kit", refs=refs)).reason == "ambiguous"
    assert _new("tools/cc-kit", refs=refs) == _garble("tools/cc-kit")


def test_ambiguity_at_a_tier_does_not_fall_through():
    plan = _plan(
        "tools/cc-kit",
        knowledge="tools/cc-kit tools/claude-code-kit",
        refs=ReferenceSet(["tools/cc-kit"]),
    )
    assert _only(plan).reason == "ambiguous"


def test_knowledge_unit_wins_over_transcript_and_references():
    plan = _plan(
        "x/cc-kit",
        knowledge="x/claude-code-kit",
        transcript="x/cc-kit",
        refs=ReferenceSet(["x/cc-kit"]),
    )
    assert (_only(plan).restored, _only(plan).tier) == ("x/claude-code-kit", "knowledge_unit")


def test_unproven_token_is_left_and_counted():
    decision = _only(_plan("tmux/cc-zz"))
    assert (decision.restored, decision.reason) == (None, "unproven")


# ── S3 guard ─────────────────────────────────────────────────────────────


def test_row_the_old_rule_could_not_produce_is_skipped():
    content = "~/.genesis/Claude Code-tmp was garbled from ~/.genesis/cc-tmp"
    row = Row(id="m", store="episodic_memory", content=content, created_at=BEFORE)
    assert (
        plan_row(
            row, aliases=ALIASES, references=INSTALL, read_transcript=_no_transcript, cutoff=CUTOFF
        )
        is None
    )


# ── creation-time cutoff (owner ruling: only rows written before the fix) ──

_QUOTE = "the repair turns ~/.genesis/Claude Code-tmp back into the real path"


def _cut(created_at: str | None, cutoff: datetime | None):
    row = Row(id="m", store="episodic_memory", content=_QUOTE, created_at=created_at)
    return plan_row(
        row, aliases=ALIASES, references=INSTALL, read_transcript=_no_transcript, cutoff=cutoff
    )


def test_row_written_after_the_fix_is_left_even_when_it_quotes_the_garble():
    assert _cut("2025-11-08T14:21:18.500000+00:00", CUTOFF) is None
    assert _cut("2025-11-07T23:23:38+00:00", CUTOFF) is None  # the cutoff itself is after


def test_row_written_before_the_fix_is_planned():
    plan = _cut("2025-11-07T23:23:37.999+00:00", CUTOFF)
    assert plan is not None and "~/.genesis/cc-tmp" in plan.new


@pytest.mark.parametrize("created_at", ["2025-10-26T18:42:37+00:00", None, "not a time"])
def test_unknown_cutoff_or_creation_time_plans_nothing(created_at):
    assert _cut(created_at, None) is None
    if created_at != "2025-10-26T18:42:37+00:00":
        assert _cut(created_at, CUTOFF) is None


def _history(
    tmp_path: Path,
    updates: list[tuple[str, str | None, str | None]],
    first_run: str | None,
    reflog: list[tuple[str, str, str]] | None = None,
) -> tuple[sqlite3.Connection, Path, dict[str, str]]:
    """A repo whose commit "fix" adds the fix's migration, and a DB recording
    ``updates`` as (started_at, old, new) by commit label, plus the migration's first run.
    ``reflog`` replaces HEAD's reflog with (old, new, ISO time) moves by label; by
    default it is empty, so only update_history can date the fix."""
    repo = _git_repo(tmp_path / "r", {"README": b"x\n"})
    # Fixed dates must not age out against the real clock: pin git's reflog expiry
    # (a test that exercises expiry sets its own value after this).
    subprocess.run(
        ["git", "-C", str(repo), "config", "gc.reflogExpireUnreachable", "never"], check=True
    )
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    shas = {
        "base": subprocess.run(
            [*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    }
    made = {"fix": "2025-11-07T00:57:04+00:00", "later": "2025-11-08T02:42:37+00:00"}
    for label, path in (("fix", FIX_MIGRATION_PATH), ("later", "later.txt")):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(label)
        subprocess.run([*git, "add", "."], check=True)
        dated = {**os.environ, "GIT_COMMITTER_DATE": made[label], "GIT_AUTHOR_DATE": made[label]}
        subprocess.run([*git, "commit", "-qm", label], check=True, env=dated)
        shas[label] = subprocess.run(
            [*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    db = sqlite3.connect(tmp_path / "g.db")
    db.execute(
        "CREATE TABLE update_history (id TEXT, started_at TEXT, old_commit TEXT, new_commit TEXT)"
    )
    db.execute("CREATE TABLE data_migrations (id TEXT, started_at TEXT, attempts INTEGER)")

    def short(label: str | None) -> str | None:  # stored shas are abbreviated
        return shas.get(label, label)[:9] if label else None

    db.executemany(
        "INSERT INTO update_history VALUES (?, ?, ?, ?)",
        [(str(i), at, short(old), short(new)) for i, (at, old, new) in enumerate(updates)],
    )
    if first_run is not None:
        db.execute("INSERT INTO data_migrations VALUES (?, ?, 1)", (FIX_MIGRATION, first_run))
    db.commit()
    zero = "0" * 40
    lines = [
        f"{shas.get(old, zero)} {shas[new]} t <t@example.com> "
        f"{int(datetime.fromisoformat(at).timestamp())} +0000\tmove\n"
        for old, new, at in reflog or []
    ]
    (repo / ".git" / "logs" / "HEAD").write_text("".join(lines))
    return db, repo, shas


PULL = "2025-11-07T14:42:37+00:00"
# a pull writes the tree before its reflog entry, so the reflog answer leads by 60 s
AT_PULL = datetime(2025, 11, 7, 14, 42, 37, tzinfo=UTC) - timedelta(seconds=60)
# a code-only pull of the fix (no update row brings it), then update.sh later
_PULLED = [("zero", "base", "2025-11-06T19:42:37+00:00"), ("base", "fix", PULL)]
_THEN_UPDATE = [("fix", "later", "2025-11-08T03:42:37+00:00")]


def test_reflog_dates_a_code_only_pull(tmp_path):
    db, repo, _ = _history(
        tmp_path,
        [("2025-11-08T03:42:37+00:00", "fix", "later")],
        None,
        reflog=_PULLED + _THEN_UPDATE,
    )
    cutoff, why = fix_cutoff(db, repo)
    assert (cutoff, "reflog" in why) == (AT_PULL, True)


@pytest.mark.parametrize(
    ("moved", "expected"),
    [
        ("2025-11-07T21:42:37+00:00", datetime(2025, 11, 7, 21, 41, 37, tzinfo=UTC)),
        ("2025-11-07T23:12:37+00:00", None),
    ],
)
def test_the_earlier_of_update_history_and_reflog_wins(tmp_path, moved, expected):
    reflog = [("zero", "base", "2025-11-06T19:42:37+00:00"), ("base", "fix", moved), *_THEN_UPDATE]
    db, repo, _ = _history(tmp_path, [(T1, "base", "fix")], None, reflog=reflog)
    assert fix_cutoff(db, repo)[0] == (expected or AT_T1)


@pytest.mark.parametrize(
    "reflog",
    [
        # broken chain: the move after the pull does not start where it ended
        [*_PULLED, ("base", "later", "2025-11-08T03:42:37+00:00")],
        # clock step: a later move is timed before the pull
        [*_PULLED, ("fix", "later", "2025-11-07T14:41:37+00:00")],
        # the fix was already checked out when the reflog begins
        [("zero", "fix", PULL), *_THEN_UPDATE],
    ],
)
def test_reflog_that_cannot_date_the_fix_fails_closed(tmp_path, reflog):
    db, repo, _ = _history(
        tmp_path, [("2025-11-08T03:42:37+00:00", "fix", "later")], None, reflog=reflog
    )
    cutoff, why = fix_cutoff(db, repo)
    assert cutoff is None and why


def test_reflog_chain_is_checked_from_before_the_fix_existed(tmp_path):
    # F-1: an early stretch on the fix, older than git's expiry cutoff, may have been
    # pruned with no gap left; the remaining move onto it is then not the first
    db, repo, _ = _history(
        tmp_path,
        [("2025-11-08T04:42:37+00:00", "fix", "later")],
        None,
        reflog=[
            ("zero", "base", "2025-11-06T19:42:37+00:00"),
            ("base", "fix", "2025-11-08T03:42:37+00:00"),
            ("fix", "later", "2025-11-08T04:42:37+00:00"),
        ],
    )
    expiry = "2025-11-07 18:42:37 +0000"  # after the fix was made, before that move
    subprocess.run(
        ["git", "-C", str(repo), "config", "gc.reflogExpireUnreachable", expiry], check=True
    )
    cutoff, why = fix_cutoff(db, repo)
    assert cutoff is None and why


def test_reflog_move_past_the_expiry_cutoff_fails_closed(tmp_path):
    db, repo, _ = _history(
        tmp_path,
        [("2025-11-08T03:42:37+00:00", "fix", "later")],
        None,
        reflog=_PULLED + _THEN_UPDATE,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "gc.reflogExpireUnreachable", "now"], check=True
    )
    cutoff, why = fix_cutoff(db, repo)
    assert cutoff is None and why


T1 = "2025-11-08T00:48:48+02:00"  # 2025-11-07T22:48:48Z
AT_T1 = datetime(2025, 11, 7, 22, 48, 48, tzinfo=UTC)


def test_fix_cutoff_is_the_update_that_brought_the_fix(tmp_path):
    db, repo, _ = _history(
        tmp_path,
        [("2025-11-04T14:34:57+02:00", "base", "base"), (T1, "base", "fix")],
        "2025-11-07T23:28:55.250000+00:00",
    )
    cutoff, why = fix_cutoff(db, repo)
    assert (cutoff, "update" in why) == (AT_T1, True)


@pytest.mark.parametrize(
    "updates",
    [
        # 1: the fixing update did not restart the server; a later one did
        [(T1, "base", "fix"), ("2025-11-08T03:42:37+00:00", "fix", "later")],
        # 3: an update started between the fixed boot and the migration's first run
        [(T1, "base", "fix"), ("2025-11-08T05:41:37+00:00", "fix", "later")],
    ],
)
def test_fix_cutoff_never_lands_after_the_fix_reached_disk(tmp_path, updates):
    db, repo, _ = _history(tmp_path, updates, "2025-11-08T05:42:37+00:00")
    assert fix_cutoff(db, repo)[0] == AT_T1


@pytest.mark.parametrize(
    ("updates", "first_run"),
    [
        # 2: a manual pull brought the fix, update.sh came later, and no reflog dates it
        ([("2025-11-08T03:42:37+00:00", "fix", "later")], "2025-11-08T04:12:37+00:00"),
        # the fix's migration ran before any update brought the fix
        ([(T1, "base", "fix")], "2025-11-07T19:42:37+00:00"),
        # an update after the fix commit was made names a commit unknown to this clone
        ([("2025-11-07T06:42:37+00:00", "deadbeef1", "deadbeef2"), (T1, "base", "fix")], None),
        # a deploy time without an offset is unknown, not UTC
        ([("2025-11-07T22:48:48", "base", "fix")], None),
        # no update at all
        ([], "2025-11-07T23:28:55+00:00"),
    ],
)
def test_fix_cutoff_fails_closed(tmp_path, updates, first_run):
    db, repo, _ = _history(tmp_path, updates, first_run)
    cutoff, why = fix_cutoff(db, repo)
    assert cutoff is None and why


def test_fix_cutoff_counts_an_update_that_started_before_the_merge(tmp_path):
    # C-1: it began just before the fix was made, fetched it after its backup, then
    # rolled back; servers it started ran fixed code, so its start is the cutoff
    early = "2025-11-07T00:42:37+00:00"
    db, repo, _ = _history(tmp_path, [(early, "base", "fix"), (T1, "base", "later")], None)
    assert fix_cutoff(db, repo)[0] == datetime(2025, 11, 7, 0, 42, 37, tzinfo=UTC)


def test_fix_cutoff_skips_updates_older_than_the_fix_commit(tmp_path):
    # an old row whose commit this clone no longer has cannot have deployed the fix
    db, repo, _ = _history(
        tmp_path,
        [("2025-03-13T02:21:06+03:00", "deadbeef1", "deadbeef2"), (T1, "base", "fix")],
        None,
    )
    assert fix_cutoff(db, repo)[0] == AT_T1


def test_fix_cutoff_needs_no_migration_run(tmp_path):
    db, repo, _ = _history(tmp_path, [(T1, "base", "fix")], None)
    assert fix_cutoff(db, repo)[0] == AT_T1


# ── N-4: title case is not all capitals, so a text proof of Cc is restored ──


def test_title_case_text_proof_is_restored():
    plan = _plan("see ~/x/Cc-tmp now", refs=ReferenceSet([]), transcript="~/x/Cc-tmp")
    assert (_only(plan).restored, _only(plan).tier) == ("~/x/Cc-tmp", "transcript")


def test_spellings_come_from_the_alias_map():
    aliases = {"k8s": "Kubernetes"}
    refs = ReferenceSet(["deploy/k8s/x.yaml"])
    assert _new("apply deploy/k8s/x.yaml", refs=refs, aliases=aliases) == "apply deploy/k8s/x.yaml"
    assert _new("edit src/genesis/cc/x.py", aliases=aliases) == "edit src/genesis/cc/x.py"


# ── transcript tier (S6) ────────────────────────────────────────────────


def _line(entry: dict) -> str:
    return json.dumps(entry) + "\n"


def _write_transcript(path: Path, *texts: dict) -> None:
    path.write_text("".join(_line(t) for t in texts))


_TOOL_RESULT = {
    "type": "user",
    "message": {"content": [{"type": "tool_result", "content": "ls ~/.genesis/cc-tmp"}]},
}
_RECALL = {
    "type": "user",
    "isMeta": True,
    "message": {"content": "[Memory | 1d | infra | id:ab] cleaned ~/.genesis/cc-tmp"},
}
_REMINDER = {
    "type": "user",
    "message": {
        "content": "hi <system-reminder>[Memory | 1d | infra | id:ab] ~/.genesis/cc-tmp</system-reminder>"
    },
}
_ECHO = {
    "type": "assistant",
    "message": {"content": [{"type": "text", "text": "recall says ~/.genesis/Claude Code-tmp"}]},
}
_SAID = {
    "type": "assistant",
    "message": {"content": [{"type": "text", "text": "I cleaned ~/.genesis/cc-tmp"}]},
}


def test_transcript_reads_only_message_text(tmp_path):
    path = tmp_path / "t.jsonl"
    _write_transcript(path, _TOOL_RESULT, _RECALL, _REMINDER, _ECHO)
    text = read_source_messages(str(path), (0, 3))
    assert text is not None
    assert "cc-tmp" not in text
    row = Row(
        id="m",
        store="episodic_memory",
        content=_garble("cleaned ~/.genesis/cc-tmp"),
        transcript_path=str(path),
        line_range=(0, 3),
        created_at=BEFORE,
    )
    plan = plan_row(
        row,
        aliases=ALIASES,
        references=ReferenceSet([]),
        read_transcript=read_source_messages,
        cutoff=CUTOFF,
    )
    assert _only(plan).reason == "unproven"


def test_transcript_proves_from_assistant_text(tmp_path):
    path = tmp_path / "t.jsonl"
    _write_transcript(path, _TOOL_RESULT, _SAID)
    row = Row(
        id="m",
        store="episodic_memory",
        content=_garble("cleaned ~/.genesis/cc-tmp"),
        transcript_path=str(path),
        line_range=(0, 1),
        created_at=BEFORE,
    )
    plan = plan_row(
        row,
        aliases=ALIASES,
        references=ReferenceSet([]),
        read_transcript=read_source_messages,
        cutoff=CUTOFF,
    )
    assert (_only(plan).restored, _only(plan).tier) == ("~/.genesis/cc-tmp", "transcript")


def test_transcript_missing_or_out_of_range_proves_nothing(tmp_path):
    path = tmp_path / "t.jsonl"
    _write_transcript(path, _SAID)
    assert read_source_messages(str(path), (0, 5)) is None
    assert read_source_messages(str(tmp_path / "gone.jsonl"), (0, 0)) is None
    assert read_source_messages(str(path), (0, 0)) == "I cleaned ~/.genesis/cc-tmp"


# ── install reference set ───────────────────────────────────────────────


def test_install_references_collects_repo_branches_and_home_names(tmp_path):
    repo = tmp_path / "repo"
    (repo / "src" / "genesis" / "cc").mkdir(parents=True)
    (repo / "src" / "genesis" / "cc" / "x.py").write_text("")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "x"], check=True)
    subprocess.run([*git, "branch", "fix/cc-preflight"], check=True)
    hook = repo / "scripts" / "hooks" / "cc-deploy-timeout-guard.py"
    hook.parent.mkdir(parents=True)
    hook.write_text("")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "add hook"], check=True)
    subprocess.run([*git, "rm", "-q", str(hook)], check=True)
    subprocess.run([*git, "commit", "-qm", "drop hook"], check=True)
    home = tmp_path / ".genesis"
    (home / "cc-tmp" / "claude-1000" / "deep").mkdir(parents=True)

    refs = set(install_references(repo, [home]))
    assert {
        "src/genesis/cc",
        "src/genesis/cc/x.py",
        "fix/cc-preflight",
        ".genesis/cc-tmp",
        ".genesis/cc-tmp/claude-1000",
        "scripts/hooks",
        "scripts/hooks/cc-deploy-timeout-guard.py",
        *EXTERNAL_SLUGS,
    } <= refs
    assert ".genesis/cc-tmp/claude-1000/deep" not in refs


def test_decision_records_the_restored_spelling():
    refs = ReferenceSet(["docs/CC-guide.md"])
    assert _only(_plan("docs/CC-guide.md", refs=refs)).spelling == ("CC",)
    assert _only(_plan("anthropics/claude-code/issues")).spelling == ("claude-code",)


def test_token_edges_align_on_whole_segments():
    assert _only(_plan("lib/cc-kit", refs=ReferenceSet(["mylib/cc-kit"]))).restored is None
    refs = ReferenceSet([".genesis/cc-tmp"])
    assert _only(_plan("/srv/app/x.genesis/cc-tmp/a", refs=refs)).restored is None
