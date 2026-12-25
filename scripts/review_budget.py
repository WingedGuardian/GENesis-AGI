#!/usr/bin/env python3
"""Authoritative review-round budget from pull-request evidence.

This policy counts ROUNDS: distinct commit heads that drew findings from a
GitHub App reviewer (before
``ROUND_RULE_CUTOVER_ISO``, heads the primary reviewed).  This module is stdlib-only so the
PreToolUse and commit hooks, the external-review runner, and maintenance CLIs can
all ask the same question.

Unknown evidence is a first-class result.  Callers must ask in an interactive
session and deny in an autonomous one; they must never reinterpret ``unknown``
as zero rounds.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from review_deadline import Deadline

SCHEMA_VERSION = 1
CODEX_REVIEW_BOT = "chatgpt-codex-connector[bot]"
MAX_PR_COMMITS_RESPONSE = 250
#: gh defaults to 30 per page, and the caps above tolerate far more than
#: that — so the default turns a large PR into dozens of SERIAL round trips,
#: which the commit hook then runs under one aggregate deadline. 100 is the
#: API maximum. It goes in the PATH: `gh api -f` sends a POST body field and
#: flips the method, which MEASURED returns 404 on every one of these reads
#: and degrades the whole lookup to `unknown` — faster than the healthy path,
#: which is exactly how it would go unnoticed.
_PAGE_SIZE = 100
MAX_PR_FILES_RESPONSE = 3000

STANDING_REVIEWED_HEAD_LIMIT = 4
GATE_DISCOVERY_ROUND_LIMIT = 2
STRONGLY_DISCOURAGED_REVIEWED_HEADS = 5

#: When rounds stopped meaning "heads the primary reviewed" and started meaning
#: "heads that drew findings from any App reviewer" (owner ruling 2026-10-01:
#: the moment the change's pull request opened). Evidence from before it keeps
#: the old rule, so no pull request's count moved at that instant; evidence
#: after it is counted by the new one. MEASURED 2026-10-01: the new rule alone
#: would have put 26 of 68 open PRs at the terminal round, against 14.
ROUND_RULE_CUTOVER_ISO = "2026-10-01T15:19:00+00:00"

#: The two real choices at a terminal round, in the words the owner reads AT the
#: approval dialog. SINGLE-SOURCED here because BOTH gates state it — the push
#: guard's review-request ask and the commit gate's fix-commit ask — and a copy
#: in each is precisely how the two drift apart. That is not hypothetical: the
#: change that introduced this framing put it in 2 of the 6 approval branches
#: across those two gates and external review found the other 4 (PR #2382).
#:
#: Safe to read as a module attribute from either gate with no local fallback,
#: for two independent reasons: each gate inserts its own ``scripts/`` at
#: ``sys.path[0]`` so gate and evaluator are always co-tree, and both reach the
#: branches that use these only after ``evaluate_pr`` returned ``status=ok``,
#: which cannot happen unless this module loaded.
TERMINAL_DECISION = (
    "The decision here is to MERGE with the outstanding issues accepted and "
    "filed, or to SEND IT BACK for rework."
)

#: The ordinary lane's terminal RULE, stating the boundary and the decision and
#: nothing about what a given approval authorizes. Interpolates the limit rather
#: than spelling "four", so a future change to STANDING_REVIEWED_HEAD_LIMIT cannot
#: leave the prose asserting the old boundary — the exact failure this PR removed,
#: where a retired cap of 7 still shaped the live four-head tier.
#:
#: ACTION-NEUTRAL on purpose, and the split below is not cosmetic. The two gates
#: authorize DIFFERENT things — the push guard a review round, the commit gate a
#: single fix commit — so a shared sentence that says "approve one further ROUND"
#: is simply false at the commit gate, and pasting it there contradicts its own
#: next sentence. Use this constant wherever the action is not a round.
#:
#: It also asserts a FOUR-head boundary, so it belongs only where the count is
#: actually four: rendering "there is no ordinary round 5" to someone already
#: holding five heads tells them something false. Past the boundary, use
#: TERMINAL_DECISION with a lead that says so.
ORDINARY_TERMINAL_RULE = (
    f"ROUND {STANDING_REVIEWED_HEAD_LIMIT} IS TERMINAL: there is no ordinary "
    f"round {STANDING_REVIEWED_HEAD_LIMIT + 1}. {TERMINAL_DECISION}"
)

#: The rule plus the clause for a gate whose approval authorizes a further ROUND.
ORDINARY_TERMINAL_NOTICE = (
    f"{ORDINARY_TERMINAL_RULE} Approve only to authorize one further round anyway, "
    "and only if that is genuinely the least costly option. An agent merge stays "
    f"bound to the round-{STANDING_REVIEWED_HEAD_LIMIT} head: a later head is "
    "merged by the owner or sent back."
)

CONFIRMATION_MARKER_TEMPLATE = "<!-- genesis-review-request head={head} kind=confirmation -->"

HOOK_SURFACE_PREFIXES = (
    "scripts/hooks/",
    ".claude/hooks/",
    "config/behavioral_rules/",
)
HOOK_SURFACE_FILES = frozenset(
    {
        "scripts/bash_safety_hook.sh",
        "scripts/review_scope.py",
        "scripts/review_state.py",
        "scripts/review_commit_epoch.py",
        "scripts/review_budget.py",
        "scripts/review_findings.py",
        "scripts/review_reflection.py",
        "scripts/review_late.py",
        "scripts/review_past_terminal.py",
        "scripts/review_deadline.py",
        "scripts/external_review.py",
        # The issue premise gate: an Action script that hooks/issue_premise_gate.py
        # imports, so its rule decides a block.
        "scripts/premise_gate.py",
        # The required-label rule and its file: the same hook imports the rule and
        # reads the file, so a change to either changes what it blocks.
        "scripts/issue_labels.py",
        # The Evidence-section rule (#5345), which the same hook imports.
        "scripts/issue_evidence.py",
        "config/issue_labels.yaml",
        # The delivery marker's parser and selection: the --check-pr delivery row
        # imports them, so a change to either changes what that row reports.
        "scripts/delivery_marker.py",
        ".claude/settings.json",
        ".codex/config.toml",
        "config/mcp_tool_classification.toml",
        "scripts/codex_external_mcp.py",
        "scripts/antigravity_workspace.py",
        "src/genesis/mcp/tool_policy.py",
        "scripts/antigravity_json.py",
        "scripts/setup_antigravity.py",
        ".agents/mcp_config.json",
        "scripts/codex_owner_mcp.py",
        "scripts/genesis_mcp_server.py",
        "src/genesis/mcp/antigravity_stdio.py",
        "scripts/codex_shared_guards.py",
        "scripts/behavioral_linter.py",
        "scripts/check_stale_pending.py",
        "scripts/content_safety_hook.py",
        "scripts/contribution_offer_hook.py",
        "scripts/edit_failure_sensor.py",
        "scripts/file_context_hook.py",
        "scripts/file_modification_audit_hook.py",
        "scripts/genesis_precompact.py",
        "scripts/genesis_session_context.py",
        "scripts/genesis_session_end.py",
        "scripts/genesis_stop_hook.py",
        "scripts/genesis_urgent_alerts.py",
        "scripts/learned_rules_context.py",
        "scripts/plan_bookmark_hook.py",
        "scripts/pretool_check.py",
        "scripts/proactive_memory_hook.py",
        "scripts/procedure_advisor.py",
        "scripts/review_enforcement_commit.py",
        "scripts/review_enforcement_prompt.py",
        "scripts/review_invalidate_on_commit.py",
        "scripts/structured_answer_capture.py",
        "scripts/surface_handoffs.py",
        "scripts/surface_open_prs.py",
        "scripts/surface_pr_updates.py",
        "config/protected_paths.yaml",
        "config/repo_topology.yaml",
        "config/external_review.yaml",
        "src/genesis/session_awareness/external_review.py",
        "src/genesis/session_awareness/external_review_config.py",
        # Named explicitly though the scripts/hooks/ prefix already covers it, so
        # a later narrowing of that prefix cannot drop it silently; its decision
        # config rides alongside.
        "scripts/hooks/main_checkout_guard.py",
        "config/main_checkout_guard.yaml",
    }
)

_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_PREFIX_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_CODEX_CLEAN_RE = re.compile(r"Codex Review:\s*Didn'?t find any major issues", re.IGNORECASE)
_REVIEWED_COMMIT_RE = re.compile(r"Reviewed commit:\**\s*`?([0-9a-fA-F]{7,40})`?", re.IGNORECASE)
_CONFIRMATION_RE = re.compile(
    r"<!--\s*genesis-review-request\s+head=([0-9a-fA-F]{40})\s+"
    r"kind=confirmation\s*-->",
    re.IGNORECASE,
)
#: An owner's "merge at head X" ruling, posted as a PR comment (owner ruling
#: 3f6ad6fb, F-B2). It only restricts which head an agent may merge.
_PIN_RE = re.compile(r"<!--\s*genesis-pin\s+head=([0-9a-fA-F]{40})\s*-->", re.IGNORECASE)
#: A first line that STARTS a pin marker (``genesis-pin`` as a whole word, so not
#: ``genesis-pin-help``) but is not the strict form: a malformed pin, which blocks.
_PIN_START_RE = re.compile(r"<!--+\s*genesis-pin(?![\w-])", re.IGNORECASE)
#: Zero-width characters str.strip() keeps; a leading one must not hide a pin.
_INVISIBLE = "\ufeff\u200b\u200c\u200d\u2060"
#: The GitHub ``authorAssociation`` values whose pin comments count: the repo's maintainers.
_PIN_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})

Runner = Callable[..., tuple[int, str, str]]


def _pin_marker(body: str) -> tuple[str | None, bool]:
    """``(head, malformed)``: the pin a comment carries, read from its FIRST
    non-blank line only, which must be the whole strict marker. Every other line
    is ignored, wherever ``genesis-pin`` appears in it: the agent posts from the
    maintainer's account, so an example it quotes (in code, a quote or prose) must
    never bind, and no markdown model is needed to tell an example from a pin.
    A first line that starts a marker but is not the strict form is malformed.
    A first line indented four or more columns (or by a tab) is an indented code
    block as GitHub renders it, so it is an example: never a pin, never malformed.
    Leading zero-width characters are dropped first, so they cannot hide a pin."""
    lines = (line.lstrip(_INVISIBLE) for line in body.splitlines())
    raw = next((line for line in lines if line.strip()), "")
    indent = raw[: len(raw) - len(raw.lstrip(" \t"))]
    if "\t" in indent or len(indent) >= 4:
        return None, False
    first = raw.strip()
    strict = _PIN_RE.fullmatch(first)
    if strict is not None:
        return strict.group(1).lower(), False
    return None, _PIN_START_RE.match(first) is not None


def _parse_external_identity_scalar(raw: str) -> object:
    """Decode the small YAML scalar subset used by the stdlib-only hook."""
    if raw.startswith('"'):
        value, end = json.JSONDecoder().raw_decode(raw)
        suffix = raw[end:]
        if suffix.strip() and (not suffix[:1].isspace() or not suffix.lstrip().startswith("#")):
            raise ValueError("unexpected content after quoted scalar")
        return value
    if raw.startswith("'"):
        match = re.fullmatch(r"'((?:[^']|'')*)'(?:\s+#.*)?\s*", raw)
        if match is None:
            raise ValueError("malformed single-quoted scalar")
        return match.group(1).replace("''", "'")
    return raw.split(" #", 1)[0].strip()


def configured_external_identity_templates() -> tuple[tuple[str, ...], str | None]:
    """Load the optional external-review identity without a YAML dependency.

    The hook tree is stdlib-only.  This reads one deliberately scalar config
    key from the shipped file and its install-local overlay; the overlay wins.
    An unreadable or malformed declared value returns an error so callers treat
    the whole budget as unknown rather than silently dropping a reviewer.
    """
    env_value = os.environ.get("GENESIS_EXTERNAL_REVIEW_IDENTITY_TEMPLATE")
    if env_value is not None:
        return ((env_value,) if env_value else ()), None

    paths = (
        Path(__file__).resolve().parents[1] / "config" / "external_review.yaml",
        Path.home() / ".genesis" / "config" / "external_review.local.yaml",
    )
    found: str | None = None
    for path in paths:
        if not path.exists():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return (), "external_identity_config_unreadable"
        for line in lines:
            match = re.match(r"^\s*report_identity_template\s*:\s*(.*?)\s*$", line)
            if not match:
                continue
            raw = match.group(1).strip()
            if not raw:
                found = ""
                continue
            try:
                value = _parse_external_identity_scalar(raw)
            except (json.JSONDecodeError, ValueError):
                return (), "external_identity_config_malformed"
            if not isinstance(value, str):
                return (), "external_identity_config_malformed"
            found = value
    return ((found,) if found else ()), None


def is_hook_surface_path(path: str) -> bool:
    """Whether a repository-relative path belongs to the enforcement surface."""
    return path in HOOK_SURFACE_FILES or any(path.startswith(p) for p in HOOK_SURFACE_PREFIXES)


def confirmation_marker(head: str) -> str:
    """The exact request marker for a full commit head."""
    normalized = str(head or "").strip().lower()
    if not _FULL_SHA_RE.fullmatch(normalized):
        raise ValueError("confirmation head must be a full 40-character SHA")
    return CONFIRMATION_MARKER_TEMPLATE.format(head=normalized)


class _BudgetExhausted(Exception):
    """The aggregate lookup budget ran out before this call could be issued.

    ``args[0]``, when present, carries the ``gh_failure:<class>`` codes recorded
    so far, so a persistent class still reaches the result."""


class _Truncated(Exception):
    """A nested connection had more nodes than one read returns."""


def _unknown(*errors: str, current_head: str = "") -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "unknown",
        "reason": "evidence_unknown",
        "reviewed_heads": [],
        "count": None,
        "current_head": current_head,
        "current_head_reviewed": None,
        "next_round": None,
        "gate_surface": None,
        "confirmation_requested": None,
        "confirmation_exempt": False,
        "approval_required": True,
        "commit_approval_required": True,
        "strongly_discouraged": True,
        "terminal_state": "unknown",
        "terminal_head": None,
        "terminal_error": "evidence_unknown",
        "confirmation_heads": [],
        "pin_heads": [],
        "pin_error": "evidence_unknown",
        "open_keys": [],
        "reflection_keys": "unknown",
        "body": None,
        "body_changed": False,
        "reviewers_reported": [],
        "expected_reviewers": [],
        "commits": [],
        "marks": [],
        "findings": [],
        "late_state": "unknown",
        "errors": [e for e in errors if e],
    }


def _iso(when: datetime | None, raw: object) -> object:
    """``when`` as ISO-8601, or ``raw`` unchanged when it carried no time."""
    return when.isoformat() if when is not None else raw


def _full_sha(value: object) -> str | None:
    token = str(value or "").strip().lower()
    return token if _FULL_SHA_RE.fullmatch(token) else None


def _resolve_sha(token: str, commits: Sequence[str]) -> tuple[str | None, str | None]:
    normalized = token.strip().lower()
    if not _PREFIX_SHA_RE.fullmatch(normalized):
        return None, "malformed_review_head"
    if len(normalized) == 40:
        if normalized not in commits:
            return None, "unresolved_review_head"
        return normalized, None
    matches = [head for head in commits if head.startswith(normalized)]
    if len(matches) != 1:
        return None, "ambiguous_review_head" if len(matches) > 1 else "unresolved_review_head"
    return matches[0], None


def _identity_regex(template: str) -> re.Pattern[str] | None:
    if not isinstance(template, str) or template.count("{head}") != 1:
        return None
    escaped = re.escape(template).replace(re.escape("{head}"), r"([0-9a-fA-F]{40})")
    return re.compile(escaped)


def _parse_time(raw: object) -> tuple[bool, datetime | None]:
    """``(ok, when)`` for an ISO-8601 UTC timestamp; ``(True, None)`` when absent.

    Compared as datetimes, never as strings: GitHub writes ``Z`` and Python
    writes ``+00:00``, and a string comparison across the two is wrong.
    """
    if raw is None:
        return True, None
    if not isinstance(raw, str):
        return False, None
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        return False, None
    if when.tzinfo is None:
        return False, None
    return True, when


#: What this module calls on ``review_findings``. A tree whose copy predates any
#: of them is version skew: the budget is unknown, never a traceback.
_FINDINGS_API = (
    "WORKFLOW_BOTS",
    "surface_only_logins",
    "is_app_login",
    "is_finding",
    "body_finding_count",
    "stated_inline_count",
    "enforced_logins",
    "declares_findings",
    "codex_comment_finding_head",
    "is_reply_wrapper",
)


def _findings_module() -> Any:
    """The sibling ``review_findings`` module, or None when absent or stale."""
    try:
        import review_findings  # noqa: PLC0415 - sibling stdlib module
    except Exception:  # noqa: BLE001 - reverse skew is unknown, never zero rounds.
        return None
    if not all(hasattr(review_findings, name) for name in _FINDINGS_API):
        return None
    return review_findings


def _is_id(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _without_ids(rows: object) -> object:
    if not isinstance(rows, list):
        return rows
    return [
        {k: v for k, v in row.items() if k != "id"} if isinstance(row, dict) else row
        for row in rows
    ]


def _mark_off_diff(events: Sequence[dict[str, Any]], changed: set[str]) -> None:
    """Give each finding an ``off_diff`` fact, parallel to its keys.

    True when the comment is anchored to a file the PR does not change NOW,
    False when the file is in the diff, and None when neither can be shown: a
    comment with no path, a body or issue-comment key, or an empty changed-file
    set (an empty answer cannot be told from a failed one, the same reading the
    merge gate uses). A reviewer anchors a comment to a file in the diff it
    read, so True means the file has left the diff since.

    ``blocking`` is never changed by it: for an inline or issue-comment key
    that flag is the level as the reviewer wrote it (a body key is always
    False, because the merge gate never scores the review-body channel), and
    this fact follows the current file set, so a later push can change it for
    an earlier round. The merge gate lists an inline floor finding that is off
    the diff and never scores it; for an INLINE key a reader that wants that
    reading takes ``blocking is True and off_diff is not True``. It does not
    hold for an issue-comment key: the merge gate does not score a Codex
    findings issue comment at all (its badge form matches none of the verdict
    channel's patterns). And off the diff is the ONE merge-gate exclusion
    stated here: a documentation path, a maintainer reply to a below-floor
    finding and a verified fix reply to a floor finding also keep a finding out of
    the merge gate's score, and none of them is in the budget."""
    for event in events:
        flags = event["source"].get("blocking")
        if not isinstance(flags, list):
            continue
        spots = event.get("paths")
        off: list[bool | None] = [None] * len(flags)
        if changed and isinstance(spots, list):
            for index, where in enumerate(spots[: len(flags)]):
                if isinstance(where, str) and where:
                    off[index] = where not in changed
        event["source"]["off_diff"] = off


def _round_source(
    item: Mapping[str, object],
    login: str,
    flagged: Sequence[int],
    in_body: int,
    top_level: Sequence[str] = (),
) -> dict[str, Any]:
    """One review's place in a round, keyed for the round reflection.

    A finding is keyed by what a reader can find it by and that never changes:
    ``c<comment id>`` for an inline comment. Findings in a review's BODY have no
    id of their own, so the review answers for them as ONE key,
    ``r<review id>:<count>``. The count is part of the key, so a body whose
    finding count changes owes a new answer. The count never sizes anything: it
    comes from reviewer-written text, and an earlier shape that built one key
    per counted finding let a malformed body allocate without bound inside a
    hook (PR #3040, round 1). A key whose id is missing is None: the round still
    counts, it just cannot be discharged by key, which ``reflection_keys``
    reports.

    ``blocking`` runs parallel to ``finding_keys``: whether each finding is at
    the always-fix floor (``review_findings.is_blocking``), None when its level
    cannot be read. A body key is False: the merge gate never scores body
    findings (owner ruling), so they never block there either.
    """
    # A sibling too old to know the floor reads unknown, never "not blocking".
    read = getattr(_findings_module(), "is_blocking", None)
    review_id = item.get("id")
    ids = item.get("top_level_ids")
    keys: list[str | None] = []
    blocking: list[bool | None] = []
    for index in flagged:
        comment_id = ids[index] if isinstance(ids, list) and index < len(ids) else None
        keys.append(f"c{comment_id}" if _is_id(comment_id) else None)
        text = top_level[index] if index < len(top_level) else None
        blocking.append(read(login, text) if read and isinstance(text, str) else None)
    if in_body:
        # Bounded before it is formatted: a sum of several maximal sections
        # passes int() and then overflows str() (4,300 digits), which would turn
        # the whole lookup unknown. Past the bound the key is unknown instead.
        bounded = 0 < in_body < 10**9
        keys.append(f"r{review_id}:{in_body}" if _is_id(review_id) and bounded else None)
        blocking.append(False)
    return {
        "id": review_id if _is_id(review_id) else None,
        "login": login,
        "submitted_at": item.get("submitted_at"),
        "finding_keys": keys,
        "blocking": blocking,
    }


def _nth_round_head(rounds: Sequence[Mapping[str, Any]], n: int) -> tuple[str | None, str | None]:
    """``(head, error)``: the head of the ``n``-th round by ``opened_at``.

    Never by list position: ``rounds`` is in commit-date order, which a rebase
    or a cherry-pick breaks. A round with no ``opened_at`` cannot be placed, so
    it may be one of the first ``n``: an error. So is a tie anywhere among the
    first ``n + 1``, since it leaves either the order or the ``n``-th unproven."""
    timed: list[tuple[datetime, str]] = []
    for row in rounds:
        ok, when = _parse_time(row.get("opened_at"))
        if not ok or when is None:
            return None, "round_opened_at_missing"
        timed.append((when, str(row.get("head"))))
    if len(timed) < n:
        return None, "fewer_rounds_than_terminal"
    timed.sort()
    first = [when for when, _ in timed[: n + 1]]
    if len(set(first)) != len(first):
        return None, "round_opened_at_tied"
    return timed[n - 1][1], None


def _earliest_marker_head(
    times: Mapping[str, datetime], untimed: set[str], order: Mapping[str, int]
) -> tuple[str | None, str | None]:
    """``(head, error)``: the earliest confirmation marker naming a PR commit.

    ``(None, None)`` when no marker names one, so the caller falls back to the
    round rule. A marker with no time, or two tied at the earliest, is an error:
    which one came first is then unknown."""
    live = {sha for sha in (*times, *untimed) if sha in order}
    if not live:
        return None, None
    if live & untimed:
        return None, "confirmation_marker_untimed"
    stamps = sorted((times[sha], sha) for sha in live)
    if len(stamps) > 1 and stamps[0][0] == stamps[1][0]:
        return None, "confirmation_marker_tied"
    return stamps[0][1], None


def evaluate_evidence(
    *,
    current_head: str,
    commit_heads: Sequence[object],
    reviews: Sequence[Mapping[str, object]],
    issue_comments: Sequence[Mapping[str, object]],
    changed_files: Sequence[Mapping[str, object] | str],
    external_identity_templates: Sequence[str] = (),
    primary_login: str = CODEX_REVIEW_BOT,
    cutover: str | None = None,
) -> dict[str, Any]:
    """Evaluate already-fetched PR evidence without I/O.

    A ROUND is a distinct head that drew findings (owner ruling 2026-10-01): a
    review by any GitHub App reviewer carrying at least one finding, by
    ``review_findings.is_finding``, or a Codex findings issue comment. Its head
    is the review's full commit SHA, whether or not a force-push has since
    removed that commit from the PR. A clean review, a Codex clean comment and
    the configured identity template CONFIRM a head (``current_head_reviewed``)
    and never add a round.

    A round advances only on the newest reviewed head (owner ruling
    2026-10-12). Every review MARKS the head it reviewed, clean or not; a finding
    review that lands on a head after one of that head's descendants was marked
    is a LATE review of an earlier round. It opens no round, and is listed in
    ``findings`` with the round it belongs to (``round_head``), for the round
    reflection to owe (``review_late``, from its cutover on). Each ``findings``
    entry carries the decision itself as ``late``, and each ``rounds`` entry
    carries ``opened_at``, so a reader never re-derives either. Membership in
    ``rounds[].reviews`` does NOT mean "not late": a late review on a head that
    already is a round is listed there too. Ancestry comes from each commit's ``parents`` when the caller
    passes ``commit_heads`` entries as ``{"sha", "parents"}``; a bare SHA knows
    no ancestry, so it never makes a review late.

    Evidence before ``cutover`` (default ``ROUND_RULE_CUTOVER_ISO``) keeps the
    old rule: every head the PRIMARY reviewed, clean included. Items carrying no
    timestamp are treated as before it. The count is the union of the two, so at
    the cutover instant it equals the old count by construction.

    ``approval_required`` is the review-request decision. Commit policy differs
    on gate PRs: the second-round fix and its one confirmation are part of round
    two, so ``commit_approval_required`` begins after that confirmation.
    """
    head = _full_sha(current_head)
    if head is None:
        return _unknown("malformed_current_head", current_head=str(current_head or ""))

    commits: list[str] = []
    # Each commit's parents, where the caller supplied them (the GraphQL read
    # does; a bare SHA, as test seams pass, carries none). Ancestry is read only
    # from this graph, never from list order: GitHub lists a PR's commits by
    # date, not by parent (MEASURED on #3203: 6 of 22 neighbours are not parent
    # and child).
    parents_of: dict[str, tuple[str, ...]] = {}
    # Each commit's tree and committer time, for readers that ask whether the
    # PR moved between two heads. Nothing here decides the count: a value that
    # is missing or unreadable is None.
    tree_of: dict[str, str] = {}
    committed_of: dict[str, datetime] = {}
    for raw in commit_heads:
        parents: tuple[str, ...] | None = None
        tree: str | None = None
        committed: datetime | None = None
        if isinstance(raw, Mapping):
            raw_parents = raw.get("parents")
            tree = _full_sha(raw.get("tree"))
            committed = _parse_time(raw.get("committed_at"))[1]
            raw = raw.get("sha")
            if raw_parents is not None:
                if not isinstance(raw_parents, list):
                    return _unknown("malformed_pr_commit", current_head=head)
                parsed = [_full_sha(p) for p in raw_parents]
                if any(p is None for p in parsed):
                    return _unknown("malformed_pr_commit", current_head=head)
                parents = tuple(p for p in parsed if p is not None)
        full = _full_sha(raw)
        if full is None:
            return _unknown("malformed_pr_commit", current_head=head)
        if full not in commits:
            commits.append(full)
        if parents is not None:
            parents_of[full] = parents
        if tree is not None:
            tree_of[full] = tree
        if committed is not None:
            committed_of[full] = committed
    if head not in commits:
        return _unknown("current_head_missing_from_commits", current_head=head)
    order = {sha: index for index, sha in enumerate(commits)}

    ancestors_memo: dict[str, frozenset[str]] = {}

    def ancestors(sha: str) -> frozenset[str]:
        """Every PR commit reachable through ``sha``'s parents, itself excluded.

        A commit with no parent record (a force-pushed head, or a bare seam SHA)
        has none known, so it can be no head's ancestor and suppresses nothing:
        a missing edge only ever makes the count larger, never smaller.
        """
        if sha in ancestors_memo:
            return ancestors_memo[sha]
        seen: set[str] = set()
        stack = list(parents_of.get(sha, ()))
        while stack:
            node = stack.pop()
            if node in seen or node not in order:
                continue  # the base branch's commits are not the PR's
            seen.add(node)
            stack.extend(parents_of.get(node, ()))
        ancestors_memo[sha] = frozenset(seen)
        return ancestors_memo[sha]

    identities: list[re.Pattern[str]] = []
    for template in external_identity_templates:
        pattern = _identity_regex(template)
        if pattern is None:
            return _unknown("invalid_external_identity_template", current_head=head)
        identities.append(pattern)

    review_findings = _findings_module()
    if review_findings is None:
        return _unknown("review_findings_unimportable", current_head=head)
    # The reviewers whose "found N" count `stated_inline_count` reads (#5789).
    stated_count_logins = review_findings.enforced_logins().get("devin-marker", frozenset())

    ok, cut = _parse_time(ROUND_RULE_CUTOVER_ISO if cutover is None else cutover)
    if not ok or cut is None:
        return _unknown("malformed_round_cutover", current_head=head)

    legacy: set[str] = set()  # the old rule's heads, before cutover
    # When each legacy head was first counted by the old rule: the earliest TIMED
    # pre-cutover evidence. A head with ANY untimed evidence (a pending review)
    # has no knowable opening: the untimed piece may be the earliest, so the
    # minimum over the timed ones alone would be a made-up boundary.
    legacy_times: dict[str, tuple[datetime, object]] = {}
    legacy_untimed: set[str] = set()
    confirmed: set[str] = set()  # heads the primary (or the identity) reviewed
    # The latest TIMED confirmation of each head, so the gate lane's terminal head
    # needs a review that came after its confirmation marker, not one before it.
    confirmed_last: dict[str, datetime] = {}
    found: dict[str, dict[str, Any]] = {}  # round head -> what landed there

    def confirm(
        sha: str,
        before: bool,
        when: datetime | None = None,
        raw: object = None,
        *,
        answers: bool = True,
    ) -> None:
        """``answers`` False: the record counts as before, but is no review that
        could answer a confirmation request (a thread-reply wrapper)."""
        confirmed.add(sha)
        if (
            answers
            and when is not None
            and (sha not in confirmed_last or when > confirmed_last[sha])
        ):
            confirmed_last[sha] = when
        if before:
            legacy.add(sha)
            if when is None:
                legacy_untimed.add(sha)
            elif sha not in legacy_times or when < legacy_times[sha][0]:
                legacy_times[sha] = (when, raw)

    def add_round(
        sha: str, login: str, findings: int, source: Mapping[str, Any] | None = None
    ) -> None:
        entry = found.setdefault(sha, {"findings": 0, "reviewers": [], "reviews": []})
        entry["findings"] += findings
        if login not in entry["reviewers"]:
            entry["reviewers"].append(login)
        if source is not None:
            entry["reviews"].append(source)

    # Who reported on which head, for the reflection's settle window. A clean
    # review reports as surely as one with findings, so every counted reviewer's
    # review lands here before the findings test below.
    reported: dict[str, set[str]] = {}

    def report(sha: str, login: str) -> None:
        reported.setdefault(sha, set()).add(login)

    # MARKS: every head some reviewer looked at, and when, clean reviews
    # included (owner ruling 2026-10-12: any review marks a head). They decide
    # whether a finding review opens a round: once a head has been reviewed, a
    # review that then lands on one of its ANCESTORS is a late review of an
    # earlier round, never a new round.
    marks: list[tuple[str, datetime | None, object]] = []

    def mark(sha: str, when: datetime | None, raw: object) -> None:
        marks.append((sha, when, raw))

    # Codex clean comments on a head that is no longer one of the PR's commits
    # (force-pushed out). They are not marks, so round counting is unchanged, but
    # ``--check-pr``'s no-change note needs them: on a Codex-only PR they are the
    # only record that the pushed-out head was reviewed at all.
    unresolved_clean: list[tuple[str, datetime | None, object]] = []

    # Every post-cutover finding review, in arrival order of the input. Which of
    # them open a round is decided below, once every mark is known.
    events: list[dict[str, Any]] = []

    surface_only = review_findings.surface_only_logins()
    for item in reviews:
        if not isinstance(item, Mapping):
            return _unknown("malformed_review_record", current_head=head)
        login = item.get("login")
        if login is None:
            # Deleted author. That account can no longer be any reviewer we
            # know, so it carries no evidence; rejecting it would wedge the PR.
            continue
        if not isinstance(login, str):
            return _unknown("malformed_review_record", current_head=head)
        primary = login == primary_login
        if item.get("state") == "PENDING" and not primary:
            # The old rule counted every primary review, pending included; keep it
            # for the legacy count. A pending review has no time, so it is placed
            # before the cutover and never opens a round under the new rule.
            continue
        if not primary and (
            not review_findings.is_app_login(login)
            or login in review_findings.WORKFLOW_BOTS
            or login in surface_only
        ):
            continue  # humans, workflow bots and CodeQL never open a round
        ok, when = _parse_time(item.get("submitted_at"))
        if not ok:
            return _unknown("malformed_review_time", current_head=head)
        # A review object always names its full commit. A missing one is a
        # malformed record, never a review of nothing.
        sha = _full_sha(item.get("commit_id"))
        if sha is None:
            return _unknown("malformed_review_head", current_head=head)
        before = when is None or when < cut
        # A thread-reply wrapper (``review_findings.is_reply_wrapper``, the
        # same test the merge gate's freshness check uses): nobody reviewed
        # the head it names, so it marks nothing. Marking less can only make
        # the count larger.
        reply_only = review_findings.is_reply_wrapper(
            item.get("state"), item.get("body"), item.get("top_level")
        )
        if primary:
            # A reply wrapper keeps its old effect on the counts, but never
            # answers a confirmation marker: it is no review of the head.
            confirm(sha, before, when, item.get("submitted_at"), answers=not reply_only)
        elif when is None:
            # Only a test seam omits the time; a non-primary review cannot be
            # placed on either side of the cutover, and dropping it undercounts.
            return _unknown("review_time_missing", current_head=head)
        if item.get("state") != "PENDING":
            report(sha, login)
            if not reply_only:
                mark(sha, when, item.get("submitted_at"))
        if before:
            continue
        top_level = item.get("top_level")
        body = item.get("body")
        if body is None:
            body = ""
        if (
            not isinstance(top_level, list)
            or not all(isinstance(b, str) for b in top_level)
            or not isinstance(body, str)
        ):
            return _unknown("review_comments_unreadable", current_head=head)
        flagged = [i for i, b in enumerate(top_level) if review_findings.is_finding(login, b)]
        in_body = review_findings.body_finding_count(login, body)
        findings = len(flagged) + in_body
        stated_inline = review_findings.stated_inline_count(login, body)
        if not top_level and isinstance(stated_inline, int) and stated_inline > 0:
            # A Devin body that delivers findings of its own (#5789) still says
            # how many it posted INLINE. None surviving is a deletion, even
            # though the body findings make the review a round: without this,
            # those would hide the deleted ones (partial deletion, with some
            # comment left, stays uncaught as below).
            return _unknown("review_findings_deleted", current_head=head)
        if (
            not top_level
            and in_body
            and stated_inline is None
            and login in stated_count_logins
            and review_findings.declares_findings(login, body)
        ):
            # The same Devin body stating no single count (two "found" lines):
            # the inline share cannot be read, so it cannot be ruled out, and
            # it stays the deletion it read as before body findings counted.
            # CodeRabbit body findings are not read through this, unchanged.
            return _unknown("review_findings_deleted", current_head=head)
        if findings:
            spots = item.get("top_level_paths")
            events.append(
                {
                    "sha": sha,
                    "when": when,
                    "login": login,
                    "findings": findings,
                    "source": _round_source(item, login, flagged, in_body, top_level),
                    # The file each flagged comment is anchored to, parallel to
                    # the source's keys (a body key has none).
                    "paths": [
                        spots[i] if isinstance(spots, list) and i < len(spots) else None
                        for i in flagged
                    ],
                }
            )
        elif not top_level and review_findings.declares_findings(login, body):
            # Its body says it posted findings and no top-level comment
            # survives: they were deleted, which must not read as a clean review.
            # Partial deletion is not caught (MEASURED 2026-10-01: declared count
            # equals surviving comments on 552 of 554 reviews, and one exception
            # is a live PR, so a strict comparison would wedge it unverified).
            return _unknown("review_findings_deleted", current_head=head)

    confirmation_heads: set[str] = set()
    # When each marker head was first requested, for the gate lane's terminal
    # head. A marker with no time cannot be placed among the others.
    confirmation_times: dict[str, datetime] = {}
    confirmation_untimed: set[str] = set()
    pin_heads: set[str] = set()
    pin_malformed = False
    for item in issue_comments:
        if not isinstance(item, Mapping):
            return _unknown("malformed_comment_record", current_head=head)
        login, author_type, body = item.get("login"), item.get("type"), item.get("body")
        if not isinstance(body, str):
            return _unknown("malformed_comment_record", current_head=head)
        ok, when = _parse_time(item.get("created_at"))
        if not ok:
            return _unknown("malformed_comment_time", current_head=head)
        # A comment can be edited. Its MARK takes the edit time and everything
        # else its creation time: a later mark makes fewer reviews late, an
        # earlier event time makes fewer late too, so each side raises the count.
        marked_raw = item.get("updated_at") or item.get("created_at")
        ok, marked = _parse_time(marked_raw)
        if not ok:
            return _unknown("malformed_comment_time", current_head=head)
        if marked is None or (when is not None and marked < when):
            marked = when  # never earlier than the comment itself
        before = when is None or when < cut
        # The confirmation marker and the identity template are matched on TEXT,
        # not on who wrote it, so a deleted author's comment still counts for both.
        for marker in _CONFIRMATION_RE.finditer(body):
            marker_head = marker.group(1).lower()
            confirmation_heads.add(marker_head)
            # Timed by the comment's LAST EDIT (``marked``), not its creation: an
            # old comment edited to carry a marker must not date the marker before
            # the review that would then seem to answer it.
            if marked is None:
                confirmation_untimed.add(marker_head)
            elif marker_head not in confirmation_times or marked < confirmation_times[marker_head]:
                confirmation_times[marker_head] = marked
        # Only a maintainer's pin counts. On a public repo anyone can comment, and a
        # stranger's stale or disagreeing pin would block every agent merge until the
        # owner removed it. Anyone else's pin-shaped text, or a deleted author's, is ignored.
        if login is not None and item.get("author_association") in _PIN_ASSOCIATIONS:
            pin_head, malformed_pin = _pin_marker(body)
            if pin_head is not None:
                pin_heads.add(pin_head)
            pin_malformed = pin_malformed or malformed_pin
        for index, pattern in enumerate(identities):
            for match in pattern.finditer(body):
                resolved, error = _resolve_sha(match.group(1), commits)
                if error == "unresolved_review_head" and not before:
                    continue  # confirms only, as for a clean comment below
                if error:
                    return _unknown(error, current_head=head)
                confirm(resolved or "", before, when, item.get("created_at"))
                # Matched on TEXT, so whoever posted it is not the reviewer: the
                # configured identity is, named by its position in the config.
                report(resolved or "", f"identity:{index}")
                # No MARK: the template is matched on text from any author, so
                # anyone could post it. A mark can make a review late and lower
                # the count, which a confirmation never could; leaving it out can
                # only make the count larger.
        if login is None or author_type is None:
            continue  # deleted author: never the primary
        if not isinstance(login, str) or not isinstance(author_type, str):
            return _unknown("malformed_comment_record", current_head=head)
        if login != primary_login or author_type != "Bot":
            continue
        if _CODEX_CLEAN_RE.search(body):
            match = _REVIEWED_COMMIT_RE.search(body)
            if match is None:
                return _unknown("clean_comment_missing_head", current_head=head)
            resolved, error = _resolve_sha(match.group(1), commits)
            if error == "unresolved_review_head" and not before:
                # After cutover a clean comment only confirms a head, and a commit
                # no longer in the PR can never be the current one.
                unresolved_clean.append((match.group(1).lower(), marked, marked_raw))
                continue
            if error:
                return _unknown(error, current_head=head)
            confirm(resolved or "", before, when, item.get("created_at"))
            report(resolved or "", login)
            mark(resolved or "", marked, marked_raw)
            continue
        is_findings, sha = review_findings.codex_comment_finding_head(body)
        if is_findings and sha is not None:
            report(sha, login)  # a report on either side of the cutover, like a review
            mark(sha, marked, marked_raw)
        if is_findings and not before:
            if sha is None:
                return _unknown("codex_findings_comment_unbound", current_head=head)
            confirm(sha, False, when)
            comment_id = item.get("id")
            events.append(
                {
                    "sha": sha,
                    "when": when,
                    "login": login,
                    "findings": 1,
                    "source": {
                        "id": None,
                        "login": login,
                        "submitted_at": item.get("created_at"),
                        # A findings comment has no review object; its own id keys it.
                        "finding_keys": [f"i{comment_id}" if _is_id(comment_id) else None],
                        # Its badge is in the comment itself.
                        "blocking": [
                            review_findings.is_blocking(login, body)
                            if hasattr(review_findings, "is_blocking")
                            else None
                        ],
                    },
                }
            )

    # Which finding reviews open a round (owner ruling 2026-10-12). A review on
    # head X opens one iff X has no round yet and no head that is a strict
    # DESCENDANT of X had been reviewed (marked, clean or not) strictly before
    # it arrived. Otherwise it is a late review of an earlier round: it joins X's
    # round when X has one, and opens nothing. Decided in arrival order, so the
    # first finding review on a head decides it (marks only accumulate, so a
    # later one could only be suppressed too). A head outside the commit graph
    # (force-pushed away) has no known descendants, so it opens a round as it
    # always did. A head the old rule already counted (``legacy``) is a round,
    # so a late review of it joins it.
    #
    # Each review's own verdict is kept as ``late``, from the SAME predicate, so
    # a reader never re-derives it: a later review on a head that already opened
    # a round is late too, and still joins that round. Marks only accumulate, so
    # once one review on a head is late every later one is.
    #
    # The predicate runs for EVERY event, so it must not scan the marks each
    # time (events x marks is quadratic at the supported 5,000-row reads, on a
    # hook path a SIGKILL fails open). Precompute, for each head, the earliest
    # time any strict descendant was marked: collapse the marks to the earliest
    # per marked head, then walk each one's ancestors once. "Some descendant mark
    # is strictly before ``when``" is then "the earliest one is".
    first_mark: dict[str, datetime] = {}
    for m_sha, m_when, _ in marks:
        if m_when is not None and (m_sha not in first_mark or m_when < first_mark[m_sha]):
            first_mark[m_sha] = m_when
    descendant_marked: dict[str, datetime] = {}
    for m_sha, m_when in first_mark.items():
        for older in ancestors(m_sha):
            if older not in descendant_marked or m_when < descendant_marked[older]:
                descendant_marked[older] = m_when

    def marked_after(sha: str, when: datetime | None) -> bool:
        """Was a strict descendant of ``sha`` marked strictly before ``when``?"""
        earliest = descendant_marked.get(sha)
        return when is not None and earliest is not None and earliest < when

    opened: dict[str, bool] = {sha: True for sha in legacy}
    first_event: dict[str, dict[str, Any]] = {}  # each head's earliest finding review
    timed = sorted(
        range(len(events)),
        key=lambda i: (events[i]["when"] is None, events[i]["when"] or cut, i),
    )
    for i in timed:
        event = events[i]
        event["late"] = marked_after(event["sha"], event["when"])
        first_event.setdefault(event["sha"], event)
        if event["sha"] not in opened:
            opened[event["sha"]] = not event["late"]
    for event in events:  # input order, so each round lists its reviews as before
        if opened[event["sha"]]:
            add_round(event["sha"], event["login"], event["findings"], event["source"])

    paths: list[str] = []
    for item in changed_files:
        if isinstance(item, str):
            paths.append(item)
            continue
        if not isinstance(item, Mapping) or not isinstance(item.get("filename"), str):
            return _unknown("malformed_changed_file", current_head=head)
        paths.append(str(item["filename"]))
        previous = item.get("previous_filename")
        if previous is not None:
            if not isinstance(previous, str):
                return _unknown("malformed_changed_file", current_head=head)
            paths.append(previous)

    gate_surface = any(is_hook_surface_path(path) for path in paths)
    _mark_off_diff(events, set(paths))
    round_heads = legacy | set(found)
    heads = sorted(round_heads)
    count = len(heads)
    current_reviewed = head in confirmed
    confirmation_requested = head in confirmation_heads

    def opened_at(sha: str) -> object:
        """When round ``sha`` opened: for a head the old rule counted, its
        earliest pre-cutover evidence, or None when any of that evidence has no
        time (a pending review, which may be the earliest); otherwise its opening
        finding review. A legacy head never takes a later post-cutover review's
        time, which would misplace it in the order of rounds."""
        if sha in legacy:
            stamp = None if sha in legacy_untimed else legacy_times.get(sha)
            return _iso(*stamp) if stamp else None
        event = first_event[sha]
        return _iso(event["when"], event["source"]["submitted_at"])

    # A head force-pushed out of the PR sorts before every live commit. This
    # order is for stable output only: it is the commit list's DATE order, so a
    # reader finds a round by its head, never by its position. Exception,
    # pending #3302-B: ``trend`` below, and the push guard's findings-per-round
    # arrow, still read this order.
    rounds = [
        {
            "head": sha,
            "legacy": sha not in found,
            "findings": found[sha]["findings"] if sha in found else None,
            "reviewers": found[sha]["reviewers"] if sha in found else [],
            "reviews": found[sha]["reviews"] if sha in found else [],
            "opened_at": opened_at(sha),
        }
        for sha in sorted(round_heads, key=lambda s: (order.get(s, -1), s))
    ]
    # The gate lane grants ONE confirmation request after its last round, and the
    # guard admits it only when the request carries the exact-head marker. That
    # marker is the one-shot token: a marker for any head other than the current
    # one means the confirmation was used. Clean reviews add no round, so without
    # this a clean confirmation would leave the count at the limit and re-grant
    # the exemption at every new head. Read as a set, never by ordering events:
    # three reviews in a row found defects in rules that inferred it from
    # commit positions or timestamps (owner ruling 2026-10-01).
    # The current head's own confirmation is spent too once the primary has
    # reviewed it: a fix commit on top of a confirmed head is past the budget.
    confirmation_spent = bool(confirmation_heads - {head}) or (
        confirmation_requested and current_reviewed
    )
    confirmation_exempt = (
        gate_surface
        and count == GATE_DISCOVERY_ROUND_LIMIT
        and not current_reviewed
        and not confirmation_requested
        and not confirmation_spent
        # A head that already drew findings is a round, not a fix to confirm.
        and head not in round_heads
    )
    if gate_surface:
        request_approval = count >= GATE_DISCOVERY_ROUND_LIMIT and not confirmation_exempt
        commit_approval = count > GATE_DISCOVERY_ROUND_LIMIT or (
            count == GATE_DISCOVERY_ROUND_LIMIT and confirmation_spent
        )
        discouraged = count >= GATE_DISCOVERY_ROUND_LIMIT and not confirmation_exempt
        reason = (
            "gate_confirmation"
            if confirmation_exempt
            else ("gate_limit" if request_approval else "within_gate_limit")
        )
    else:
        request_approval = count >= STANDING_REVIEWED_HEAD_LIMIT
        commit_approval = request_approval
        discouraged = count >= STRONGLY_DISCOURAGED_REVIEWED_HEADS
        reason = "ordinary_limit" if request_approval else "within_ordinary_limit"

    # The TERMINAL HEAD (owner ruling 3f6ad6fb, 2026-11-25): past terminal, the
    # one head an agent may merge at. Past terminal is ``commit_approval`` in both
    # lanes. Ordinary lane: the head of the STANDING_REVIEWED_HEAD_LIMIT-th round
    # by ``opened_at``, never by list position (the list is in commit-date order,
    # see below). Gate lane: the head of the earliest confirmation marker that is
    # still a PR commit and was reviewed after the marker, else the
    # GATE_DISCOVERY_ROUND_LIMIT-th round. A round or marker that cannot be placed (no time, or a tie) is ``unknown``: the merge
    # gate blocks on it and never guesses.
    terminal_state, terminal_head, terminal_error = "below", None, None
    if commit_approval:
        terminal_state = "past"
        if gate_surface:
            # Only a marker whose head the primary (or the identity) reviewed
            # AFTER the marker: a marker is matched on text from any author, so
            # a marker-only comment must not move the terminal head, and a
            # review from before the marker answers no confirmation request.
            # Any other marker falls back to the round rule.
            terminal_head, terminal_error = _earliest_marker_head(
                {
                    s: t
                    for s, t in confirmation_times.items()
                    if s in confirmed_last and confirmed_last[s] > t
                },
                {s for s in confirmation_untimed if s in confirmed},
                order,
            )
            if terminal_head is None and terminal_error is None:
                terminal_head, terminal_error = _nth_round_head(rounds, GATE_DISCOVERY_ROUND_LIMIT)
        else:
            terminal_head, terminal_error = _nth_round_head(rounds, STANDING_REVIEWED_HEAD_LIMIT)
        if terminal_error is not None:
            terminal_state, terminal_head = "unknown", None

    # Every live pin must hold (F-B2): the newest does not win, so two heads disagree.
    pin_error = None
    if pin_malformed:
        pin_error = "malformed_pin"
    elif any(sha not in order for sha in pin_heads):
        pin_error = "pin_not_in_pr"
    elif len(pin_heads) > 1:
        pin_error = "pins_disagree"

    # Live rounds only: a head a force-push removed has no position, so its place
    # in this order (and so in the trend) would be a guess.
    scored = [r["findings"] for r in rounds if r["findings"] is not None and r["head"] in order]
    trend = None
    if len(scored) >= 2:
        trend = (
            "rising"
            if scored[-1] > scored[-2]
            else "falling"
            if scored[-1] < scored[-2]
            else "flat"
        )
    # The open round is the CURRENT HEAD's own round, found by identity. The
    # order of ``rounds`` follows the PR's commit list, which GitHub sorts by
    # date, not ancestry: after a rebase or cherry-pick a commit can be listed
    # after the head. Nothing may take a meaning from that order (#3302), except
    # ``trend`` and the guard's findings arrow until #3302-B.
    by_head = {r["head"]: r for r in rounds}
    if not rounds:
        round_state = "none"
    elif head in round_heads:
        round_state = "open"
    else:
        round_state = "complete"

    # What a round reflection must answer for, read by review_reflection.status
    # and by the commit gate, which denies a content commit while any is owed.
    # The current head's round only, and only while it is open. A LATE review (one that opened no round, above) never lands here: it
    # is listed in ``findings`` with the round it belongs to, and ``review_late``
    # owes those keys from its cutover on.
    seen: dict[str, None] = {}  # ordered and linear, however many keys arrive
    keys_known = True
    if round_state == "open":
        for source in by_head[head]["reviews"]:
            for key in source["finding_keys"]:
                if key is None:
                    keys_known = False
                else:
                    seen.setdefault(key)
        # A head the old rule counted may carry findings that were never keyed,
        # even when a post-cutover review on the same head was. The old rule did
        # not read findings, so a head the primary reviewed CLEAN before the
        # cutover reads the same way: unknown. Fail-closed, and only a PR whose
        # current head predates the cutover can reach it.
        keys_known = keys_known and head not in legacy
    open_keys = list(seen)
    # Who the settle window waits for: every reviewer that reported on ANY other
    # head of this PR, clean reviews included (a reviewer that reviewed an
    # earlier push is the best predictor of one still to come). Before any other
    # head was reviewed there is nobody, and the reader then waits the whole
    # window: a reviewer that has not posted yet is indistinguishable from one
    # that never will.
    expected = sorted({login for sha, who in reported.items() if sha != head for login in who})

    # Every post-cutover finding review and the round it belongs to: its own
    # head's round, else (a late review of a head that never opened one) the
    # newest round head it descends from, else None. None means either no
    # earlier round, or no single newest one (the two sides of a merge both
    # opened rounds); a reader must never take it as owed by nobody.
    # ``late`` is the review's own verdict from the round rule above. When
    # ``current_head`` is the PR's tip, as ``evaluate_pr`` always passes it, a
    # review on it is never late (the tip has no descendant in the PR), so late
    # keys never enter ``open_keys``; a caller passing an older head gets no such
    # guarantee. ``late_state`` says whether
    # every finding OUTSIDE the open round could be keyed; it is kept apart from
    # ``reflection_keys`` so an unkeyable finding there cannot make a known open
    # round unknown. Times here are normalised ISO-8601 (``+00:00``), so a
    # reader never compares GitHub's ``Z`` form with Python's as strings.
    def round_of(sha: str) -> str | None:
        if sha in round_heads:
            return sha
        older = {r for r in ancestors(sha) if r in round_heads}
        # The newest by ANCESTRY: the one round head every other candidate is an
        # ancestor of. Two incomparable candidates (the two sides of a merge) have
        # no newest, and list order (by date) cannot pick one: None, never a guess.
        newest = [r for r in older if older - {r} <= ancestors(r)]
        return newest[0] if len(newest) == 1 else None

    open_head = head if round_state == "open" else None
    findings_out: list[dict[str, Any]] = []
    late_known = True
    for event in events:
        keys = list(event["source"]["finding_keys"])
        # The open round's own keys are already judged by ``reflection_keys``.
        in_open_round = event["sha"] == open_head and opened[event["sha"]]
        if not in_open_round and any(k is None for k in keys):
            late_known = False
        findings_out.append(
            {
                "head": event["sha"],
                "submitted_at": _iso(event["when"], event["source"]["submitted_at"]),
                "login": event["login"],
                "keys": keys,
                "blocking": list(event["source"].get("blocking") or [None] * len(keys)),
                "off_diff": list(event["source"].get("off_diff") or [None] * len(keys)),
                "round_head": round_of(event["sha"]),
                "late": event["late"],
            }
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "status": "ok",
        "reason": reason,
        "reviewed_heads": heads,
        "count": count,
        "current_head": head,
        "current_head_reviewed": current_reviewed,
        "next_round": count + 1,
        "gate_surface": gate_surface,
        "confirmation_requested": confirmation_requested,
        "confirmation_exempt": confirmation_exempt,
        "approval_required": request_approval,
        "commit_approval_required": commit_approval,
        "strongly_discouraged": discouraged,
        "terminal_state": terminal_state,
        "terminal_head": terminal_head,
        "terminal_error": terminal_error,
        "confirmation_heads": [
            {
                "head": sha,
                "created_at": (
                    None
                    if sha in confirmation_untimed or sha not in confirmation_times
                    else confirmation_times[sha].isoformat()
                ),
            }
            for sha in sorted(confirmation_heads)
        ],
        "pin_heads": sorted(pin_heads),
        "pin_error": pin_error,
        "rounds": rounds,
        "round_state": round_state,
        "trend": trend,
        "legacy_heads": len(legacy),
        "open_keys": open_keys,
        "reflection_keys": "ok" if keys_known else "unknown",
        "reviewers_reported": sorted(reported.get(head, set())),
        "expected_reviewers": expected,
        # ``parents`` is None where the caller gave no ancestry, so a reader can
        # tell "unknown" from a root commit (``[]``). ``tree`` and
        # ``committed_at`` are None where the read did not carry them.
        "commits": [
            {
                "sha": sha,
                "parents": list(parents_of[sha]) if sha in parents_of else None,
                "tree": tree_of.get(sha),
                "committed_at": committed_of[sha].isoformat() if sha in committed_of else None,
            }
            for sha in commits
        ],
        "marks": [{"head": sha, "at": _iso(when, raw)} for sha, when, raw in marks],
        # A SHORT sha as the comment wrote it: it no longer resolves against the
        # PR's commits, so only the commits API can expand it.
        "unresolved_clean_heads": [
            {"head": sha, "at": _iso(when, raw)} for sha, when, raw in unresolved_clean
        ],
        "findings": findings_out,
        "late_state": "ok" if late_known else "unknown",
        "errors": [],
    }


def _default_runner(argv: Sequence[str], *, timeout: float) -> tuple[int, str, str]:
    try:
        result = subprocess.run(
            list(argv), capture_output=True, text=True, timeout=timeout, check=False
        )
        return result.returncode, result.stdout, result.stderr
    except Exception as exc:  # noqa: BLE001 - classified by _gh_failure_class, never raised
        # The exception TYPE, never its text: a subprocess timeout must read as
        # `timeout` there, the same as an exception the harness wrapper catches.
        return 1, "", f"runner_failed:{type(exc).__name__}"


def _json_lines(raw: str, source: str) -> tuple[list[dict[str, Any]] | None, str | None]:
    rows: list[dict[str, Any]] = []
    for line in (raw or "").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            return None, f"{source}_malformed"
        if not isinstance(item, dict):
            return None, f"{source}_malformed"
        rows.append(item)
    return rows, None


#: Every GraphQL connection is read 100 nodes at a time (the API maximum) and
#: followed by cursor. The page bound turns a runaway PR into ``unknown`` rather
#: than an unbounded serial walk under the commit hook's deadline: 50 pages is
#: 5,000 reviews or comments, against a MEASURED maximum of 94 reviews on one PR
#: over the 300 most recent (2026-09-29). Commits and files keep their own REST
#: ceilings below, which stop the walk long before this does.
_GRAPHQL_MAX_PAGES = 50

#: The whole of ONE read (every page of it), not one call. Each page keeps the
#: 8s cap a REST ``--paginate`` process had for its entire walk, so without this
#: a many-page read could run to 50 x 8s. MEASURED 2026-09-29: a 1,971-file PR
#: pages 20 times in 13.2s (the old REST files walk took 7.4s). 20s leaves such
#: a PR readable and holds the worst case for the whole lookup (two reads plus
#: the rename fallback) to 48s, under the 60s the push guard is registered for
#: -- where an overrun is a SIGKILL that lets the command through. A PR too
#: large to read in time is ``unknown``, exactly as the REST walk hitting its
#: 8s cap was.
_GRAPHQL_READ_SECONDS = 20.0

#: Error codes that mean only "GitHub could not be read just now": a failed or
#: timed-out read, or a lookup that ran out of its time budget. The ONLY codes
#: an install-local ask switch (`hooks.asks.review_request`) may treat as
#: transient. Everything else that reads as unknown -- deleted findings,
#: truncated responses, a malformed record, a configuration error, a head
#: that moved -- is persistent or a tamper signal and must keep asking.
#: `gh_failure:<class>` entries ride along with these codes (see
#: `_gh_failure_class`). Only the classes in TRANSIENT_GH_FAILURES count: an
#: auth failure, a not-found, a 4xx or an unclassified failure (`other`,
#: `runner_raised`) is not "GitHub could not answer just now" and keeps asking.
TRANSIENT_ERRORS = frozenset(
    {
        "graphql_unreadable",
        "graphql_read_timeout",
        "final_head_unreadable",
        "files_unreadable",
        "lookup_budget_exhausted",
    }
)

TRANSIENT_GH_FAILURES = frozenset({"timeout", "hook_deadline", "network", "rate_limited"})


def _transient_gh_failure(code: str) -> bool:
    cls = code[len("gh_failure:") :]
    if cls in TRANSIENT_GH_FAILURES:
        return True
    return cls.startswith("http_5") and len(cls) == 8 and cls[5:].isdigit()


def errors_are_transient(errors: Any) -> bool:
    """True when ``errors`` is a non-empty list of transient read failures only."""
    if not isinstance(errors, list) or not errors:
        return False
    return all(
        isinstance(e, str)
        and (e in TRANSIENT_ERRORS or (e.startswith("gh_failure:") and _transient_gh_failure(e)))
        for e in errors
    )


def failure_errors(failures: Sequence[str]) -> list[str]:
    """``gh_failure:<class>`` for EVERY distinct failed-call class, first-seen order.

    The vocabulary is small and fixed, so this stays bounded. Cutting the list to
    the first few dropped a late persistent class (auth, not_found) behind
    recovered transient ones, and errors_are_transient() then read the whole
    result as transient.

    Classes of calls that RECOVERED on retry are kept on purpose: a recovered
    `auth` or `other` makes an otherwise transient result ask. That is the safe
    direction for an approval prompt; do not drop them to save a prompt.
    """
    return [f"gh_failure:{cls}" for cls in dict.fromkeys(failures)]


def _gh_failure_class(stderr: str) -> str:
    """A short, fixed-vocabulary class for a failed gh call (never raw stderr).

    The raw text can carry account details, so only the class is kept. The
    point is that one occurrence says WHY a read failed, not only that it did.
    """
    text = stderr or ""
    if text.startswith("runner_failed:"):
        kind = text.split(":", 1)[1]
        if kind == "TimeoutExpired":
            return "timeout"
        # The caller's timeout_for refused to issue the call: production's
        # review_deadline.bounded_timeout raises DeadlineExpired (a RuntimeError
        # subclass), and the wrapper records the CONCRETE type name.
        if kind in ("DeadlineExpired", "RuntimeError"):
            return "hook_deadline"
        return "runner_raised"
    low = text.lower()
    if "rate limit" in low or "secondary rate" in low:
        return "rate_limited"
    code = re.search(r"\bHTTP (\d{3})\b", text)
    if code:
        return f"http_{code.group(1)}"
    # Persistent classes before `timeout`: an auth message that also mentions a
    # timeout must keep asking, never read as transient.
    if "auth" in low or "credential" in low or "token" in low:
        return "auth"
    if "timed out" in low or "timeout" in low or "deadline exceeded" in low:
        return "timeout"
    if "could not resolve" in low:
        return "not_found"
    if "connection" in low or "network" in low or "dial tcp" in low or "eof" in low:
        return "network"
    return "other"


#: One connection per REST endpoint the lookup used to call, projected to the
#: fields ``evaluate_evidence`` reads and nothing more.
_GRAPHQL_CONNECTIONS = {
    "reviews": (
        "reviews(first: 100, after: $after_reviews) { pageInfo { hasNextPage endCursor } "
        "nodes { fullDatabaseId state submittedAt body author { login __typename } "
        "commit { oid } comments(first: 100) { pageInfo { hasNextPage } "
        "nodes { fullDatabaseId replyTo { id } body path } } } }"
    ),
    "comments": (
        "comments(first: 100, after: $after_comments) { pageInfo { hasNextPage endCursor } "
        "nodes { fullDatabaseId body createdAt updatedAt authorAssociation "
        "author { login __typename } } }"
    ),
    "files": (
        "files(first: 100, after: $after_files) { pageInfo { hasNextPage endCursor } "
        "nodes { path changeType } }"
    ),
    "commits": (
        "commits(first: 100, after: $after_commits) { pageInfo { hasNextPage endCursor } "
        "nodes { commit { oid committedDate tree { oid } "
        "parents(first: 100) { totalCount nodes { oid } } } } }"
    ),
}

#: A changed file GraphQL reports this way had an earlier path, and GraphQL does
#: not expose it. The earlier path decides the hook surface (a file renamed OUT of
#: it is still a gate change), so a PR carrying one falls back to the REST files
#: read, which does.
_GRAPHQL_PATH_CHANGING = frozenset({"RENAMED", "COPIED"})


def _graphql_query(names: Sequence[str]) -> str:
    params = "".join(f", $after_{name}: String" for name in names)
    fields = " ".join(_GRAPHQL_CONNECTIONS[name] for name in names)
    return (
        f"query($owner: String!, $name: String!, $number: Int!{params}) "
        "{ repository(owner: $owner, name: $name) { pullRequest(number: $number) "
        f"{{ headRefOid body {fields} }} }} }}"
    )


def _graphql_author(author: object) -> tuple[str | None, str | None]:
    """The REST ``user.login`` / ``user.type`` pair for a GraphQL author.

    GraphQL names a GitHub App by its bare app slug; REST, and every login
    constant in the hooks, carries a ``[bot]`` suffix. MEASURED 2026-09-29:
    ``chatgpt-codex-connector`` in GraphQL is ``chatgpt-codex-connector[bot]`` in
    REST. Keyed on ``__typename == "Bot"``, so a human whose login happens to
    match a bot slug is never promoted. A deleted account is ``None`` in GraphQL
    (REST substitutes a ``ghost`` user); both carry no reviewer identity.
    """
    if author is None:
        return None, None
    if not isinstance(author, dict):
        raise ValueError("author")
    login, kind = author.get("login"), author.get("__typename")
    if not isinstance(login, str) or not isinstance(kind, str):
        raise ValueError("author")
    if kind == "Bot" and not login.endswith("[bot]"):
        login = f"{login}[bot]"
    return login, kind


def _node_id(node: Mapping[str, object]) -> int | None:
    """The REST id of a review, review comment or issue comment, or None.

    Read from ``fullDatabaseId``, never ``databaseId``: GitHub deprecated the
    latter on these types because it cannot hold a 64-bit id (MEASURED
    2026-10-07 by schema introspection, announced removal 2024-07-01), and ids
    here already exceed 2**31. The value is a BigInt, which GraphQL sends as a
    JSON string. An absent or malformed id is None and never fails the read: an
    id only keys a reflection, so it must not be able to turn the round count
    unknown for every PR.
    """
    raw = node.get("fullDatabaseId")
    # Bounded before int(): past 4,300 digits int() raises, which would land in
    # the malformed-read handler and turn the whole PR unknown.
    if isinstance(raw, str) and len(raw) <= 20 and raw.isascii() and raw.isdigit():
        raw = int(raw)
    return raw if _is_id(raw) else None


def _graphql_rows(name: str, nodes: object) -> tuple[list[dict[str, Any]], bool]:
    """Convert one page of nodes to the REST row shapes. Raises ValueError."""
    if not isinstance(nodes, list):
        raise ValueError(name)
    rows: list[dict[str, Any]] = []
    path_changed = False
    for node in nodes:
        if not isinstance(node, dict):
            raise ValueError(name)
        if name == "reviews":
            login, _ = _graphql_author(node.get("author"))
            commit = node.get("commit")
            if commit is not None and not isinstance(commit, dict):
                raise ValueError(name)
            submitted = node.get("submittedAt")
            if node.get("state") != "PENDING" and not isinstance(submitted, str):
                raise ValueError(name)  # a submitted review always carries its time
            thread = node.get("comments")
            if not isinstance(thread, dict) or not isinstance(thread.get("nodes"), list):
                raise ValueError(name)
            info = thread.get("pageInfo")
            if not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool):
                raise ValueError(name)
            if info["hasNextPage"]:
                # Past 100 comments on ONE review the rest are unread, and an
                # unread finding is an uncounted round (MEASURED 2026-09-29: max 16).
                raise _Truncated
            top_level = []
            top_level_ids = []
            top_level_paths = []
            for comment in thread["nodes"]:
                if not isinstance(comment, dict) or not isinstance(comment.get("body"), str):
                    raise ValueError(name)
                if comment.get("replyTo") is None:
                    top_level.append(comment["body"])
                    top_level_ids.append(_node_id(comment))
                    # The file the comment is anchored to; None when GitHub gives none.
                    path = comment.get("path")
                    top_level_paths.append(path if isinstance(path, str) and path else None)
            rows.append(
                {
                    "id": _node_id(node),
                    "login": login,
                    "commit_id": (commit or {}).get("oid"),
                    "state": node.get("state"),
                    "submitted_at": submitted,
                    "body": node.get("body"),
                    "top_level": top_level,
                    "top_level_ids": top_level_ids,
                    "top_level_paths": top_level_paths,
                }
            )
        elif name == "comments":
            login, kind = _graphql_author(node.get("author"))
            rows.append(
                {
                    "id": _node_id(node),
                    "login": login,
                    "type": kind,
                    "author_association": node.get("authorAssociation"),
                    "body": node.get("body"),
                    "created_at": node.get("createdAt"),
                    "updated_at": node.get("updatedAt"),
                }
            )
        elif name == "files":
            path = node.get("path")
            if not isinstance(path, str):
                raise ValueError(name)
            if node.get("changeType") in _GRAPHQL_PATH_CHANGING:
                path_changed = True
            rows.append({"filename": path, "previous_filename": None})
        else:
            commit = node.get("commit")
            if not isinstance(commit, dict):
                raise ValueError(name)
            # Every parent is read. A missing edge would not only leave a late
            # review counted (the safe side) but could make round_of's "one newest
            # round ancestor" falsely unique, so a parent list that did not come
            # back complete makes the whole read unknown.
            parents = commit.get("parents")
            if not isinstance(parents, dict) or not isinstance(parents.get("nodes"), list):
                raise ValueError(name)
            total = parents.get("totalCount")
            if not isinstance(total, int) or total != len(parents["nodes"]):
                raise ValueError(name)
            oids = []
            for parent in parents["nodes"]:
                if not isinstance(parent, dict) or not isinstance(parent.get("oid"), str):
                    raise ValueError(name)
                oids.append(parent["oid"])
            # Facts for a reader, never for the count: a missing or odd value
            # is None here and decides nothing in this module.
            tree = commit.get("tree")
            tree_oid = tree.get("oid") if isinstance(tree, dict) else None
            committed = commit.get("committedDate")
            rows.append(
                {
                    "sha": commit.get("oid"),
                    "parents": oids,
                    "tree": tree_oid if isinstance(tree_oid, str) else None,
                    "committed_at": committed if isinstance(committed, str) else None,
                }
            )
    return rows, path_changed


def _review_digest(rows: Sequence[Mapping[str, object]], rf: Any) -> list[tuple[object, ...]]:
    """What decides the verdict in each review row, without the prose.

    The re-read must agree with the first read on everything the count depends
    on. Comparing raw bodies instead would turn every reviewer EDIT between the
    two reads (CodeRabbit marks its comments "Addressed" right after a push, the
    moment sessions commit) into ``unknown``, which denies dispatched sessions.
    """
    digest: list[tuple[object, ...]] = []
    for row in rows:
        login = row.get("login")
        body = row.get("body") if isinstance(row.get("body"), str) else ""
        tops = row.get("top_level") if isinstance(row.get("top_level"), list) else []
        named = isinstance(login, str)
        # Ids are deliberately NOT compared. They key only the round reflection,
        # and a comment deleted and reposted between the two reads would make
        # them differ: comparing them would add a path to ``unknown`` that the
        # count never had (PR #3040, round 1). The keys then come from the first
        # read, and the next lookup reads the repost.
        digest.append(
            (
                login,
                row.get("commit_id"),
                row.get("state"),
                row.get("submitted_at"),
                len(tops),
                tuple(named and isinstance(b, str) and rf.is_finding(login, b) for b in tops),
                rf.body_finding_count(login, body) if named else 0,
                rf.declares_findings(login, body) if named else False,
                rf.stated_inline_count(login, body) if named else None,
                # Whether the review MARKS its head: an empty review with no
                # comment is a reply wrapper, which marks nothing.
                bool(body.strip()),
            )
        )
    return digest


#: Result keys that are advisory output for readers, not budget policy. The
#: double-read stability check ignores them, so a change that touches only them
#: (a Codex clean comment on a force-pushed-out head landing between the reads)
#: cannot turn an ok budget into unknown.
_ADVISORY_RESULT_KEYS = frozenset({"unresolved_clean_heads"})


def _policy_view(result: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in result.items() if k not in _ADVISORY_RESULT_KEYS}


def _evaluate_pr_inner(
    repo: str,
    pr: int | str,
    *,
    external_identity_templates: Sequence[str] | None = None,
    runner: Runner = _default_runner,
    timeout_for: Callable[[float], float] | None = None,
    budget_seconds: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Fetch and evaluate one PR.  Every failed endpoint yields ``unknown``.

    ``budget_seconds`` caps the WHOLE lookup, not each call. The per-call caps
    below are 6-8s each and run serially, so a degraded-but-not-dead GitHub can
    keep every individual call inside its own cap while the total runs to ~36s.
    A caller living under a harness timeout needs the aggregate bound instead:
    the PreToolUse commit hook is registered for 10s, and an overrun SIGKILLs
    it, which FAILS OPEN — the commit proceeds with neither this budget check
    nor the review-current and depth checks that run after it.

    Exhausting the budget yields ``unknown`` like any other unreadable endpoint,
    which denies autonomous sessions and asks a human. Slow is treated as
    unreadable on purpose: both mean the evidence did not arrive, and only the
    reason differs.

    Default is ``None`` — unbounded, the behaviour every non-hook caller had
    before. ``monotonic`` is a seam so the deadline can be tested without
    sleeping; it is monotonic rather than wall-clock so an NTP step cannot
    expire or extend a live budget.
    """
    if not repo or "/" not in repo or not str(pr).isdigit():
        return _unknown("invalid_pr_identity")

    if external_identity_templates is None:
        external_identity_templates, config_error = configured_external_identity_templates()
        if config_error:
            return _unknown(config_error)

    # The reviewer whose reviewed heads are rounds is THE primary
    # (`review_findings.CODEX_LOGIN`), the same reviewer merge freshness requires,
    # read from that one definition rather than a copy here. An unimportable
    # module is unknown, never "Codex by default".
    review_findings = _findings_module()
    try:
        if review_findings is None:
            raise ImportError("review_findings")
        primary_login = review_findings.primary_reviewer_login()
    except Exception:  # noqa: BLE001 - reverse skew is unknown, never zero rounds.
        return _unknown("review_findings_unimportable")

    timeout_for = timeout_for or (lambda seconds: seconds)
    deadline = Deadline.after(budget_seconds, monotonic=monotonic)
    # A call given less than this cannot complete a TLS handshake plus a GitHub
    # round trip, so issuing it would burn the remaining budget to arrive at the
    # same `unknown` — with the timeout landing INSIDE the caller's harness
    # window rather than before it.
    floor = 0.75

    def run(argv: list[str], seconds: float) -> tuple[int, str, str]:
        remaining = deadline.remaining()
        if remaining is not None:
            if deadline.exhausted(minimum_useful=floor):
                raise _BudgetExhausted(failure_errors(failures))
            seconds = min(seconds, remaining)
        try:
            return runner(argv, timeout=timeout_for(seconds))
        except Exception as exc:  # noqa: BLE001 - classified, never raised
            return 1, "", f"runner_failed:{type(exc).__name__}"

    repo_owner, _, repo_name = repo.partition("/")
    #: Classes of the failed gh calls, in order, reported beside the error code.
    failures: list[str] = []

    def unknown(*errors: str, current_head: str = "") -> dict[str, Any]:
        return _unknown(*errors, *failure_errors(failures), current_head=current_head)

    def snapshot(names: Sequence[str]) -> tuple[dict[str, Any] | None, str | None]:
        """The PR head plus every page of the named connections, in ONE query.

        It replaced five REST reads (head, reviews, issue comments, files,
        commits) plus a second head read and a re-read of the mutable two.
        MEASURED 2026-09-29, old vs new ``evaluate_pr`` over all 70 open PRs:
        identical results on every one; old median 5.21s / p90 5.98s / max
        10.78s, new median 1.54s / p90 1.80s / max 2.33s -- against the 7.5s the
        commit hook allows. A lookup past that budget reads as ``unknown``, which
        asks in the foreground and denies a dispatched session; how often the
        old path hit it was not counted (a same-day run under the budget saw 0
        of 70, an earlier one showed a p90 above it).

        Every page re-reads ``headRefOid`` and the PR body; a head that moves
        between pages is the same race the final head read below exists to
        catch, and a body that moves is reported as ``body_moved``.
        """
        rows: dict[str, list[dict[str, Any]]] = {item: [] for item in names}
        cursors: dict[str, str] = {}
        pending = list(names)
        head: str | None = None
        body: str | None = None
        body_moved = False
        path_changed = False
        read = Deadline.after(_GRAPHQL_READ_SECONDS, monotonic=monotonic)
        # Failures recorded by an EARLIER snapshot say nothing about this one: a
        # recovered failure there must not make this read's budget exhaustion look
        # transient.
        failures_before = len(failures)
        for _page in range(_GRAPHQL_MAX_PAGES):
            # ONE clock reading decides both whether to call and how long the
            # call may take. Two readings leave a gap a stall can fall into:
            # past the deadline it raised out of `evaluate_pr` (Codex P2,
            # #2594); just short of it, it issued a call too small to finish.
            left = read.remaining()
            if left is None or left < floor:
                if _page and len(failures) == failures_before:
                    # Pages were read and no call failed: the PR's evidence is too
                    # large to read in this budget. That holds on every attempt, so
                    # it is NOT on the transient allowlist (it keeps asking).
                    return None, "graphql_read_budget_pages"
                return None, "graphql_read_timeout"
            argv = [
                "gh",
                "api",
                "graphql",
                "-f",
                f"query={_graphql_query(pending)}",
                "-f",
                f"owner={repo_owner}",
                "-f",
                f"name={repo_name}",
                "-F",
                f"number={pr}",
            ]
            for item in pending:
                if item in cursors:
                    argv += ["-f", f"after_{item}={cursors[item]}"]
            rc, raw, err = run(argv, min(8.0, left))
            if rc != 0:
                failures.append(_gh_failure_class(err))
                # One retry: a single failed read used to decide the whole
                # result, which surfaced as an "unreadable history" prompt for
                # PRs a later read handled fine. Only while the read budget
                # still covers a useful call.
                left = read.remaining()
                if left is None or left < floor:
                    return None, "graphql_unreadable"
                rc, raw, err = run(argv, min(8.0, left))
                if rc != 0:
                    failures.append(_gh_failure_class(err))
                    return None, "graphql_unreadable"
            try:
                payload = json.loads(raw)
                # gh exits non-zero on an `errors` response, including one that
                # carries partial `data` (MEASURED 2026-09-29). Checked here too,
                # so partial evidence can never be counted if that ever changes.
                if payload.get("errors"):
                    return None, "graphql_errors"
                data = payload["data"]["repository"]["pullRequest"]
            except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
                return None, "graphql_malformed"
            if not isinstance(data, dict):
                return None, "graphql_malformed"
            page_head = data.get("headRefOid")
            if not isinstance(page_head, str):
                return None, "graphql_malformed"
            # The body is compared on every page, as the head is: an edit seen
            # on a later page of this read must not be lost.
            page_body = data.get("body")
            if isinstance(page_body, str):
                if body is None:
                    body = page_body
                elif page_body != body:
                    body_moved = True
            if head is None:
                head = page_head
            elif page_head != head:
                return None, "head_changed_during_evaluation"
            following: list[str] = []
            for item in pending:
                connection = data.get(item)
                if not isinstance(connection, dict):
                    return None, f"{item}_malformed"
                try:
                    page_rows, changed = _graphql_rows(item, connection.get("nodes"))
                except _Truncated:
                    return None, f"{item}_comments_truncated"
                except ValueError:
                    return None, f"{item}_malformed"
                rows[item].extend(page_rows)
                path_changed = path_changed or changed
                info = connection.get("pageInfo")
                if not isinstance(info, dict):
                    return None, f"{item}_malformed"
                more = info.get("hasNextPage")
                if not isinstance(more, bool):
                    return None, f"{item}_malformed"
                if more:
                    cursor = info.get("endCursor")
                    if not isinstance(cursor, str) or not cursor:
                        return None, f"{item}_malformed"
                    cursors[item] = cursor
                    following.append(item)
            if not following:
                return (
                    {
                        "head": head,
                        "body": body,
                        "body_moved": body_moved,
                        "path_changed": path_changed,
                        **rows,
                    },
                    None,
                )
            pending = following
        return None, f"{pending[0]}_response_truncated"

    # Each seam short-circuits its own read, as each REST call's seam did, so a
    # test that supplies every input issues no call at all.
    seams = {
        "reviews": "_TEST_GH_CODEX_REVIEWS",
        "comments": "_TEST_GH_CODEX_COMMENTS",
        "files": "_TEST_REVIEW_BUDGET_FILES",
        "commits": "_TEST_REVIEW_BUDGET_COMMITS",
    }
    test_head = os.environ.get("_TEST_REVIEW_BUDGET_HEAD")
    needed = [item for item, env_name in seams.items() if os.environ.get(env_name) is None]
    first: dict[str, Any] | None = None
    if needed or test_head is None:
        first, error = snapshot(needed)
        if error or first is None:
            return unknown(error or "graphql_unreadable", current_head=test_head or "")
        if test_head is None:
            test_head = str(first["head"]).strip()

    fetched: dict[str, list[dict[str, Any]]] = {}
    for item, env_name in seams.items():
        raw = os.environ.get(env_name)
        if raw is None:
            fetched[item] = list((first or {}).get(item) or [])
            continue
        rows, error = _json_lines(raw, item)
        if error:
            return _unknown(error, current_head=test_head)
        fetched[item] = rows or []

    if first is not None and "files" in needed and first.get("path_changed"):
        rc, raw, err = run(
            [
                "gh",
                "api",
                f"repos/{repo}/pulls/{pr}/files?per_page={_PAGE_SIZE}",
                "--paginate",
                "--jq",
                ".[] | {filename: .filename, previous_filename: .previous_filename}",
            ],
            8,
        )
        if rc != 0:
            failures.append(_gh_failure_class(err))
            return unknown("files_unreadable", current_head=test_head)
        rows, error = _json_lines(raw, "files")
        if error:
            return _unknown(error, current_head=test_head)
        fetched["files"] = rows or []

    # Both connections carry the REST endpoints' hard response ceilings. Landing
    # exactly on one cannot prove the evidence is complete, so the budget is
    # unknown rather than under-counted or misclassified as an ordinary PR.
    if len(fetched["commits"]) >= MAX_PR_COMMITS_RESPONSE:
        return _unknown("commits_response_truncated", current_head=test_head)
    if len(fetched["files"]) >= MAX_PR_FILES_RESPONSE:
        return _unknown("files_response_truncated", current_head=test_head)

    # The final read pins the head AND the mutable evidence: a review or a
    # confirmation comment posted after the first read but before the head check
    # leaves the head unchanged while the snapshot under-counts the budget. One
    # query re-reads both and their policy evidence must agree -- the race window
    # shrinks to the last call rather than the whole fetch block. (Neither API
    # offers a point-in-time read; this narrows, not closes, it.)
    final_head = os.environ.get("_TEST_REVIEW_BUDGET_HEAD_AFTER")
    if final_head is None and os.environ.get("_TEST_REVIEW_BUDGET_HEAD") is not None:
        final_head = test_head
    # The commit graph is re-read too: it decides which reviews are late, and the
    # PR's commit list can change (a base branch moving) while its head does not.
    mutable = [item for item in ("reviews", "comments", "commits") if item in needed]
    second: dict[str, Any] | None = None
    if final_head is None or mutable:
        second, error = snapshot(mutable)
        if error or second is None:
            if error == "graphql_unreadable":
                error = "final_head_unreadable"
            return unknown(error or "final_head_unreadable", current_head=test_head)
        if final_head is None:
            final_head = str(second["head"]).strip()
    if final_head != test_head:
        return _unknown("head_changed_during_evaluation", current_head=final_head)
    comments_changed = False
    for item in mutable:
        again = (second or {}).get(item)
        if item == "reviews":
            same = _review_digest(again or [], review_findings) == _review_digest(
                fetched[item], review_findings
            )
        else:
            # Ids never decide the count, so they never decide this either (see
            # _review_digest): a repost between the reads is not a new unknown.
            same = _without_ids(again) == _without_ids(fetched[item])
        if item == "comments":
            comments_changed = not same
        elif not same:
            return _unknown("evidence_changed_during_evaluation", current_head=final_head)

    commit_heads: list[str | dict[str, Any]] = []
    for item in fetched["commits"]:
        sha = item.get("sha")
        if not isinstance(sha, str):
            return _unknown("commits_malformed", current_head=test_head)
        # A seam row may omit parents; the evaluator then knows no ancestry.
        # ``tree`` and ``committed_at`` ride along when the read carried them.
        facts = {k: item[k] for k in ("parents", "tree", "committed_at") if item.get(k) is not None}
        commit_heads.append({"sha": sha, **facts} if facts else sha)

    def evaluate(comments: list[dict[str, Any]]) -> dict[str, Any]:
        return evaluate_evidence(
            current_head=test_head,
            commit_heads=commit_heads,
            reviews=fetched["reviews"],
            issue_comments=comments,
            changed_files=fetched["files"],
            external_identity_templates=external_identity_templates,
            primary_login=primary_login,
        )

    result = evaluate(fetched["comments"])
    if comments_changed:
        # Unrelated comment churn need not manufacture an approval boundary.
        # Delegate relevance to the complete policy, including reflection keys,
        # marks and reviewer attribution -- not only count or approval. Unknown
        # projections cannot establish stability, even when they match.
        again_result = evaluate((second or {}).get("comments") or [])
        if (
            result["status"] != "ok"
            or again_result["status"] != "ok"
            or _policy_view(result) != _policy_view(again_result)
        ):
            return _unknown("evidence_changed_during_evaluation", current_head=final_head)
    # The PR body, for the reflection's acceptance points. It is not evidence
    # the count rests on, so a body edited between the two reads leaves the
    # count standing; but acceptance must bind the body as it now is, so the
    # final read's body is the one returned, and two reads that disagree return
    # no body and say so (``body_changed``), for the reader to refuse rather
    # than check acceptance against either.
    reads = [s for s in (first, second) if s is not None]
    bodies = [s.get("body") for s in reads]
    result["body_changed"] = any(s.get("body_moved") for s in reads) or (
        len(bodies) == 2 and bodies[0] != bodies[1]
    )
    result["body"] = None if result["body_changed"] or not bodies else bodies[-1]
    # A test that supplies every input makes no read, so it names the body too.
    seam_body = os.environ.get("_TEST_REVIEW_BUDGET_BODY")
    if seam_body is not None and not reads:
        result["body"] = seam_body
    return result


def evaluate_pr(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """`_evaluate_pr_inner`, with the aggregate-budget stop turned into a result.

    The budget stop is an exception rather than a return code so it cannot be
    mistaken for one endpoint failing: it must abandon the whole lookup, and a
    sentinel return would have to be re-checked at every call site — which is
    the shape that lets one missed check issue another 8-second call.
    """
    try:
        return _evaluate_pr_inner(*args, **kwargs)
    except _BudgetExhausted as exc:
        # The classes of calls that failed before the stop travel with it: a
        # persistent one (auth, not_found) must keep the result non-transient.
        recorded = exc.args[0] if exc.args else []
        return _unknown("lookup_budget_exhausted", *recorded)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", required=True)
    # `default=None`, NOT `[]`. An empty list is a real value meaning "no
    # reviewer identities", so passing it suppresses the `None` branch that
    # loads `report_identity_template` from the shipped and install-local
    # config. On an install with a configured secondary reviewer the CLI then
    # omitted those reviewed heads and could report standing authorization
    # while the hook callers — which do take the `None` branch — reported that
    # approval was required. Two answers to the same question from one module.
    parser.add_argument("--external-identity-template", action="append", default=None)
    args = parser.parse_args(argv)
    result = evaluate_pr(
        args.repo,
        args.pr,
        external_identity_templates=args.external_identity_template,
    )
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
