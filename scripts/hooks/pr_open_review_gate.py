#!/usr/bin/env python3
"""PreToolUse (Bash): `gh pr create` needs an independent review of the branch first.

The commit gate's marker proves a session wrote an evidence file, not that anyone
else read the change (``review_state.py``: "NOT tamper-proof"). This reads what Claude
Code itself records instead: the session's subagent transcripts, and for a run whose
final line carries no stop reason, the completion notice Claude Code writes into the
session's own transcript (#4921, ``_run_ended``). A PR opens when a reviewer subagent of
this session finished a run tied to this branch, or when the owner said yes in chat and
the session added ``# pr-review-waived``.

GUARD AXIOMS
  VERDICT: block, with a logged override. An owner ruling, not a measured harm: the
    audit behind it found 5-18% of 496 PRs unreviewed and no significant difference
    in later findings.
  AUDIENCE: the agent. The message says what to run.
  BACKGROUND: a normal dispatch runs outside any repo, so repo hooks never load
    (``cc/invoker.py``, ``cc_span_settings_path``) and this does not fire. A dispatch
    inside a worktree does load it: it can run a reviewer, and the override is refused
    because nobody is there to give the yes.

THE SPEC CHECK has its own axioms.
  VERDICT: block, with a logged override (``# departure-approved``). The reason is an
    owner ruling (690d49c6, b135a143, 6c0d0d59), not a measured harm: the three recorded
    departures were against plans, and none had a spec; a graded reviewer caught both
    known departures and passed both clean controls in a pre-registered test of 4 cases.
  AUDIENCE: the agent. The refusal lists the material lines and the ways through.
  BACKGROUND: a normal dispatch never loads the hook; a dispatch in a worktree can run
    the reviewer, and the override is refused there.
  WHAT IT READS: the last non-empty line of each finished, tied ``genesis-architect``
    run (``Spec check: <CLEAN|CONTRADICTS|NOT GIVEN> <spec>.md``; a bare ``<spec>`` counts
    when ``<spec>.md`` exists in the spec folder, AM-35), that run's
    ``Contradicts:`` lines, and the create's ``Spec:`` line through ``pr_body_reader``.
    A spec-named run with no verdict, a ``Spec:`` line with no verdict, or an unreadable
    body when a spec-named run exists is refused, and no sigil clears it: a reviewer run
    clears the first two, a readable body (``--body-file`` or a quoted heredoc) the third. A
    CONTRADICTS is replaced only by a run whose prompt names this branch or worktree. A run
    whose message mentions ``Spec check:`` but does not end on a valid verdict is "could not
    verify" until a newer run prints one (AM-28, AM-32; an unreadable record stays no evidence
    either way). WHICH SPEC A CREATE OWES (#5229): a body naming spec X owes every
    reviewed name in X's family (X and ``<X stem>.*.md``; a name with a verdict or left
    unverified): its could-not-verify and its CONTRADICTS (AM-3), read over every tied
    run. Every create, whatever its body, also owes everything left by the runs whose
    prompt names this branch or worktree, read by the rule above and checked first
    (AM-2). Inside that set only a newer run naming this branch or worktree clears a
    hold, and the refusal says so. A body naming no spec owes every tied run, as above.
    A malformed verdict from a run whose prompt names specs holds only through those
    names; one naming no spec holds every create. WHICH RUN IS THIS BRANCH'S below decides
    which runs may clear (#5240); a run it unties still holds all of the above. Residual: a
    hold from a run the ``here`` test does not count as naming this branch (it names
    neither, a branch with no ``/`` or ``-``, a worktree's bare name with no ``-``, or,
    for the main checkout, only its path) is set aside when the body names another spec
    with a verdict; for a branch whose name the test skips, name the worktree path (in
    the main checkout, which has none, name a branch the test counts). A body whose
    ``Spec:`` lines name several specs owes each (AM-1): a further ``.md`` word counts when
    it is a reviewed name, or a file in the spec folder that is not a report of a spec
    already named. Residual: a spec the ``Spec:`` parser does not read (a bare name with no such
    file, a numbered or table form, a mention outside a ``Spec:`` line) is not owed. A
    create that cannot be judged ("could not verify") is tied to a review only
    through its body's first ``Spec:`` spec (AM-30);
    when its body cannot be read either, any spec-named run refuses it (AM-33). When the
    records cannot be read in time, it needs ``# departure-approved`` together with
    ``# pr-review-waived`` (AM-25), since no review was verified either.
    ``# pr-review-waived`` never skips the spec.

WHY NOTHING IS STORED. Everything needed already exists when the question is asked, so
this adds no marker, no receipt and nothing to retire. The threat model is autopilot,
not an adversary: hooks run as the session's user, so a session could forge a file.

SCOPE. Only where ``genesis.yaml`` declares a public repo, and the create targets it or a
repository proven not Genesis's (below). The target is read from an
explicit ``--repo`` or ``GH_REPO``, else what `gh repo set-default` stored, else any remote of
the checkout. No declared repo
means out of scope, as for ``_no_pr_block_applies`` and for its reason: a clone that
declares nothing must not be refused. An unreadable ``genesis.yaml`` looks the same, so it
turns this off too, and the session is told. The wiring ships to every clone; this
predicate is what confines it. OUT OF SCOPE IS A POSITIVE ANSWER: another repo named by a
command this can read in full, the stored default or every remote naming another repo, or git
saying this directory is no repository or has no
remote. A target that could not be established is "could not verify", never out of scope.
A target named another repo is IN scope when ``repo_scope.classify_slug`` proves it is not
Genesis's (``other``: a profile README, a scratch repo), so a PR there also follows a
review (spec AM-3). Genesis's own repositories (``own``), a same-named repository under
another owner, and anything the classifier cannot prove (``unknown``) stay out of scope.

FAIL DIRECTION. Evidence that cannot be read blocks and says "could not verify", since
failing open would retire the gate silently on a Claude Code format change. The repair
path is the override. A module that cannot load blocks through ``degraded_exit``. One
stated exception (#5240): when the worktree or branch list cannot be read or parsed, that
list stays empty and runs tie by it as before, and the session is told so; refusing would
add a block for a check that passes without it. A spent budget is still "could not verify".

NOT COVERED: Codex (it does not run these hooks), the server-side openers (they run
``gh`` as a subprocess), spellings the parser cannot resolve to ``gh`` (a program held
in a variable, an alias, a shell function, a script, a command piped to ``bash``, process
substitution, ``find -exec``, ``flock``, ``watch``, ``script -c``, ``ssh``, ``gh api``,
``hub``), a script earlier in the command that changes the branch, and environment or
config spellings of a repo beyond the plain ones (``source ./e.sh``, ``GIT_CONFIG_GLOBAL``).
These need a deliberate spelling, which the threat model excludes. With no stored default
and more than one remote, any remote naming the public repo puts a create in scope;
`gh repo set-default` or ``--repo`` settles it. On the host side, the gate reads a hostless
``owner/repo`` against ``GH_HOST`` only: a login to a single enterprise host in gh's own
config (which gh would also use) reads as GitHub.com and is gated, a hostless selector naming
the public repo is gated whatever ``GH_HOST`` says, only the ``GH_HOST`` the hook inherits is
read (a command that sets or clears it before a hostless create is not), and a remote reached
through an ssh host alias stays out of scope as unproven. A first-step ``cd`` that is piped or sent to
the background runs in a subshell and is not caught. A command the parser cannot read at all (over its length bound, a
subcommand built by expansion, ``eval``) is not judged here: the push guard's blind-spot
net refuses it, and a test pins that.

A REVIEW COUNTS FOR THE BRANCH, not for a commit: review then fix is the normal flow,
so later commits do not void it. A review of the branch's first commit therefore
still passes after fifty more. What the reviewer concluded is not read, except a ``genesis-architect`` run's closing
``Spec check:`` verdict and its ``Contradicts:`` lines (THE SPEC CHECK above). Nor is
what it was asked, beyond a spec file it names: a finished reviewer tied to the branch counts, even one asked a design
question, and a branch with no commits passes the same way.

WHICH RUN IS THIS BRANCH'S (#5240, ``pr_review_tie``). A record's ``gitBranch`` is the
SESSION's branch when the reviewer started, not the reviewer's own, so the prompt decides
first. The first worktree path it names decides: this checkout ties; another worktree
(listed by ``git worktree list``, or, for a create with a checkout, a reaped one under the
main tree's ``.claude/worktrees``) does not; a detached one ties only when the prompt names
this branch or this worktree's bare name. With no such path, a prompt naming this branch or
worktree ties, and one naming only another branch (a local branch, or a listed remote's,
with ``/`` or ``-``, not the base) does not. With neither, the recorded branch or the
directory decides, as before. A run the prompt unties never counts as the review and
clears nothing, but its holds count wherever the old tie ties it, so a wrong untie costs a
re-run review, never a lost contradiction. A path ties with `//` and `.` collapsed, where
the old tie compared its raw text; where a `..` leads may untie a run, never tie it, since
a `..` can climb out of one path joined to another. Each refusal that asks for a review names the
path to put first. Residuals: a run naming nothing still ties through the session's branch;
a review of two worktrees that lists the other first, and a stacked PR's review naming only
its parent, are untied though they read this branch (re-run naming this worktree first); a
design review whose first path is this checkout ties though it reviewed nothing of the
branch; a worktree mid-rebase lists as detached; a review from a detached worktree naming
only a PR number unties; a review naming this worktree through a `..` unties, while a `..`
out of this checkout's own path to a place no listed worktree covers ties through its
spelling (not where the `..` leads), as the old tie did; a relative path is read from the main tree; a path spelled with
``$HOME``, ``${...}`` or ``file://``, glued to the word before it (``Worktree:/...``), or
through a symlink, is not read as a path, and another user's ``~name/...`` is read as
some other place; a
worktree or branch that no longer exists
reads as named by nothing, except a reaped worktree under the main tree, which with a
checkout unties even when it was this branch's own earlier worktree. A word-like branch or
worktree name (`follow-up`) is tied by the word in a prompt. An unknown base branch turns
the other-branch half off, so only a worktree path unties. Another worktree's bare name (no
`/`) is not read as naming it.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from hook_input import degraded_exit, field, read_payload, run_guard  # noqa: E402
except Exception:  # noqa: BLE001 — exit 1 is NON-blocking; see degraded_exit.
    if __name__ != "__main__":
        raise
    # hook_input is what would report this, so report it by hand. os._exit so a broken
    # diagnostic stream cannot replace the exit 2.
    try:
        print(
            "GUARD DEGRADED (pr_open_review_gate): shared hook_input is incompatible; "
            "BLOCKING until the hook tree is repaired.",
            file=sys.stderr,
        )
    finally:
        os._exit(2)

# Literal, and above the import it recovers from. Over-blocking here is one repair away.
_DEGRADED_GATED = r"\bgh\b[^\n]*\bpr\b[^\n]*\b(?:create|new)\b"

try:
    import pr_body_reader  # noqa: E402
    from hook_output import print_json_bounded  # noqa: E402
    from pr_review_tie import (  # noqa: E402, F401 (re-exported: the helpers moved, #5240)
        NO_OTHERS,
        Others,
        _branch_is_distinctive,
        _branch_named,
        _is_inside,
        _path_words,
        _prompt_words,
        _worktree_named,
        names_this_worktree,
        others_from,
        parse_refs,
        parse_worktrees,
        tie,
    )
    from shell_parse import (  # noqa: E402
        _GH_FLAG_TABLE,
        _gh_option,
        analyze_checked,
        excise_data_heredoc,
        gh_pr_subcommand,
        gh_requests_help,
        git_subcommand,
        git_subcommand_index,
        has_trailing_override,
        mentions,
    )
except Exception as _exc:  # noqa: BLE001 — exit 1 is NON-blocking; see degraded_exit.
    if __name__ != "__main__":
        raise
    degraded_exit("pr_open_review_gate", gated=_DEGRADED_GATED, exc=_exc)

try:
    import discarded_write  # noqa: E402
except Exception:  # noqa: BLE001 — the note is cosmetic; a failed import must not exit 1
    discarded_write = None  # type: ignore[assignment]

SIGIL = "pr-review-waived"
#: The owner's yes to a departure a spec-named reviewer graded material (build-session,
#: "Building from a spec"). Refused when no owner is present (a dispatched
#: session or a detached builder: ``guard._owner_absent``); logged.
DEPARTURE_SIGIL = "departure-approved"
#: The decision each sigil records, in words. A refusal's REMEDY names this, never the
#: sigil's syntax (the merge gate's ``_OWNER_DECISIONS`` says why); build-session gives
#: the syntax beside each label. A refusal of a sigil the command carried still names it.
_OWNER_DECISIONS = {SIGIL: "PR-review waiver", DEPARTURE_SIGIL: "spec-departure approval"}
#: Who is refused a sigil, in the refusals' words (``guard._owner_absent``).
_NO_OWNER = "no owner is present in this session (a dispatched session or a detached builder)"
_ARCHITECT = "genesis-architect"
#: A run's verdict line, after an optional leading and trailing `**` is removed.
_VERDICT = re.compile(r"spec check:\s*(clean|contradicts|not given)(?:\s+(\S+))?", re.IGNORECASE)
#: A line of the reviewer's final message that reports a material contradiction.
_CONTRADICTS_LINE = re.compile(r"(?:- |\*\*)?contradicts:", re.IGNORECASE)
#: A PR body's `Spec:` line, whose first word names the spec.
_BODY_SPEC = re.compile(
    r"^[ \t]*(?:[-*>][ \t]+)?(?:\*\*)?spec(?:\*\*)?:(?:\*\*)?[ \t]*(\S+)",
    re.IGNORECASE | re.MULTILINE,
)
#: The rest of a spec path after its folder, up to the `.md` that ends it.
_SPEC_TAIL = re.compile(r"([^\s`'\"<>()*|#\[\]]+?\.md)(?![\w.-])")
#: Splits a prompt into the words a path can be (W3: linear, unlike a pattern search).
_PROMPT_SPLIT = re.compile(r"[\s`'\"<>()\[\]]+")
_BODY_OPTIONS = frozenset({"-b", "--body", "-F", "--body-file"})

#: The whole word pair, read through `mentions` as `git_push_guard` reads it: a word split
#: by quotes or a line break is still named, in the text the shell assembles.
_MENTION_GH = re.compile(r"\bgh\b")
_MENTION_CREATE = re.compile(r"\b(?:create|new)\b")

#: Reviewers, a closed list: a builder that happens to read code is not a review.
_REVIEWER_TYPES = frozenset(
    {
        "genesis-architect",
        "genesis-security-reviewer",
        "feature-dev:code-reviewer",
        "pr-review-toolkit:code-reviewer",
        "pr-review-toolkit:silent-failure-hunter",
        "pr-review-toolkit:pr-test-analyzer",
        "pr-review-toolkit:type-design-analyzer",
        "pr-review-toolkit:comment-analyzer",
        "superpowers:code-reviewer",
    }
)
#: The built-in /code-review leaves no reviewer type: it runs as `general-purpose` with
#: this recipe header as its prompt (measured on Claude Code 2.1.299 at low and high). If a
#: later version rewords it, the gate stops and names /deep-review, which still counts.
_CODE_REVIEW_RECIPE = re.compile(r"`\w+ effort → ")

#: Earlier steps of a command that leave the branch where it was. Only git's own
#: subcommands are judged this way: the parser also reads heredoc body lines as steps, so
#: "anything unknown moved the branch" would refuse most real creates (219 of 388 had an
#: earlier step; measured over 400 sessions). `remote` is absent: it can create the target.
_STILL_ON_BRANCH_GIT = frozenset(
    {
        "add",
        "commit",
        "diff",
        "fetch",
        "grep",
        "log",
        "ls-files",
        "merge-base",
        "pull",
        "push",
        "rev-list",
        "rev-parse",
        "show",
        "status",
    }
)
#: Earlier steps that may change which repository the directory is, or points at.
_RETARGETING_GIT = frozenset({"clone", "config", "init", "remote", "worktree"})
#: How a prompt's words are cut. A branch or path is compared to a whole word.
#: Quoted text, blanked before looking for an assignment: a PR title may mention one.
_QUOTED = re.compile("'[^']*'|\"[^\"]*\"")
_SETS_GH_REPO = re.compile(
    r"\bGH_REPO=|\bunset\b[^;&|\n]*\bGH_REPO\b|\benv\b[^;&|\n]*-u\s*GH_REPO\b"
)
_QUOTED_GH_REPO = re.compile("['\"]GH_REPO=")
#: Steps that change directory, followed by ``_effective_cwd`` only in the plain `cd` form.
_DIRECTORY_STEPS = frozenset({"cd", "pushd", "popd"})
_ENV_CHDIR = re.compile(r"\benv\b[^;&|\n]*\s(?:-C|--chdir)")

#: Each create re-reads the whole command, so a command with hundreds of them could outrun
#: the budget, and a killed hook lets it run. 387 of 388 real commands held one create and
#: the other held two (measured over 400 sessions).
_MAX_CREATES = 20

#: The whole run, git and transcripts together, against the 30 s registration in
#: settings.json: the harness killing a hook lets the command RUN. Measured on a live
#: install: 0.4 s at worst across 150 real creates.
_BUDGET_S = 20.0
_GIT_TIMEOUT_S = 5.0
_deadline: float | None = None
#: A first line carries the whole prompt, which can be long; past this it is not read.
_FIRST_LINE_MAX = 2 * 1024 * 1024
#: The final assistant line is near the end. A run that ends in a larger tool output
#: than this reads as unfinished, which asks for one more review, not a wrong pass.
_TAIL_MAX = 4 * 1024 * 1024
#: A meta file is a few short fields.
_META_MAX = 64 * 1024


class _Unverifiable(Exception):
    """The evidence could not be read: distinct from "there is none"."""

    remedy = (
        "A review alone does not clear this. Where you can, run one plain `gh pr create` on "
        "its own, with literal --repo and --head values and --body-file, and retry. If this "
        "command only "
        "writes text that mentions a create, use the Write tool: a heredoc body reads as "
        "commands here."
    )


class _BudgetSpent(_Unverifiable):
    """The hook's time budget ran out (AM-25: the departure yes, with the review waiver)."""

    remedy = "Retry the create: a spent budget is usually a slow moment, not a lasting state."


class _RecordsUnreadable(_Unverifiable):
    """The session's subagent records could not be read. A readable finished reviewer settles it."""

    remedy = (
        "Run /deep-review or a code-reviewer agent, wait for it to finish, then retry. If this "
        "still says so, Claude Code's record format has changed."
    )


def _time_left() -> float:
    """Seconds left of the one budget this run has; raises when it is spent."""
    if _deadline is None:
        return _GIT_TIMEOUT_S
    left = _deadline - time.monotonic()
    if left <= 0:
        raise _BudgetSpent("the check ran past the hook's time budget")
    return left


def _git_run(cwd: str | None, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", *(["-C", cwd] if cwd else []), *args],
            capture_output=True,
            text=True,
            errors="surrogateescape",  # a ref name or path need not be UTF-8 (#5240)
            timeout=min(_GIT_TIMEOUT_S, _time_left()),
            env={**os.environ, "LC_ALL": "C"},  # its message is read below
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _Unverifiable(f"git could not be read ({type(exc).__name__})") from exc


def _git(cwd: str | None, *args: str) -> str | None:
    """A git read in ``cwd``: None if git answered no, raises if it did not answer."""
    done = _git_run(cwd, *args)
    return done.stdout.strip() if done.returncode == 0 else None


def _remotes(cwd: str | None) -> str:
    """This directory's remotes; empty only when git says it is no repository or has none.

    A nonzero exit is not that answer: a directory an earlier step has yet to create, a
    corrupt config and refused ownership all exit 128 too.
    """
    done = _git_run(cwd, "remote", "-v")
    if done.returncode == 0:
        return done.stdout
    if "not a git repository" in done.stderr:
        return ""
    raise _Unverifiable("git could not read this directory's remotes")


def _require_regular(path: Path) -> None:
    """Refuse a FIFO or device: opening one blocks past any budget, and a killed
    hook lets the command run."""
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise OSError(f"not a regular file: {path.name}")


def _first_line(path: Path) -> dict:
    _require_regular(path)
    with open(path, errors="replace") as f:
        line = f.readline(_FIRST_LINE_MAX)
    return json.loads(line)


def _prompt_text(line: dict) -> str:
    content = (line.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    return " ".join(str(b.get("text") or "") for b in content or [] if isinstance(b, dict))


def _final_message(path: Path) -> dict | None:
    """The message of the run's last assistant line, if there is one."""
    _require_regular(path)
    size = path.stat().st_size
    with open(path, "rb") as f:
        f.seek(max(0, size - _TAIL_MAX))
        chunk = f.read().decode(errors="replace")
    lines = chunk.split("\n")
    if size > _TAIL_MAX:
        lines = lines[1:]  # the cut landed mid-line
    for raw in reversed(lines):
        _time_left()
        if not raw.strip():
            continue
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if line.get("type") != "assistant":
            continue
        return line.get("message") or {}
    return None


def _finished(message: dict | None) -> bool:
    """Whether a run's final assistant turn ended it normally.

    Not "the last line is text": a running reviewer's lines are often text-only, and one
    stopped by a usage limit ends in text on a synthetic model line (both measured over
    1,183 reviewer transcripts). A finished run's final line can also carry
    ``stop_reason: null`` (82 of 1,330 runs, 12 sessions, CC 2.1.299, 2026-12-15, #4921);
    `_run_ended` settles those from the parent's completion notice.
    """
    if message is None:
        return False
    return message.get("stop_reason") == "end_turn" and message.get("model") != "<synthetic>"


#: How far back through the parent transcript a completion notice is looked for. A
#: finished run's notice is written seconds after its last record (measured 0.05 to 11 s,
#: one install, 2026-12-15), so a recent reviewer's sits in the tail; parents reach
#: hundreds of MB, and 64 MB of the largest measured covered days of session. Past this
#: the run reads as unfinished: one more review, never a wrong pass.
_NOTICE_SCAN_MAX = 64 * 1024 * 1024
_NOTICE_CHUNK = 4 * 1024 * 1024
#: Records within a file are not written in time order: an ``attachment`` or ``user`` record
#: can land up to about 20 minutes after newer ones (85 of 18,449 stamped lines more than
#: 60 s out of order, the worst 19.5 min, one 46 MB transcript, 2026-12-16). So the scan
#: stops only once it is this far before the oldest cutoff asked; an early stop would
#: refuse a finished run again.
_NOTICE_SLACK_S = 3600.0
_NOTICE_HEAD = re.compile(r"<task-notification>\n<task-id>([A-Za-z0-9_-]+)</task-id>\n")
_NOTICE_STATUS = re.compile(r"<status>([a-z_]+)</status>")
#: A record's own ``timestamp`` key, read without parsing the line. Claude Code writes
#: compact JSON; the optional spaces are for hand-written records. A string value holding
#: the same text is escaped (``\"timestamp\"``), so it does not match; a nested key may,
#: and at worst ends the scan early: unfinished, never a wrong pass.
_STAMP = re.compile(rb'"timestamp"\s*:\s*"([0-9T:.\-]+Z)"')


def _when(value: object) -> datetime.datetime | None:
    """A record's ``timestamp`` as an aware datetime, or None."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo is not None else None  # naive and aware never compare


class _NoticeScan:
    """The parent transcript's completion notices, read backwards on demand (#4921).

    Only a record the harness writes counts: ``type == "queue-operation"`` with
    ``operation == "enqueue"``, its ``content`` starting with the notice header. The same
    text quoted in an assistant record, a tool result or another run's ``<result>`` is
    none of these. ``remove`` records repeat the text up to hours later and never count.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.found: dict[str, tuple[datetime.datetime, str]] = {}  # newest per id
        self.oldest: datetime.datetime | None = None
        self.done = False
        self.end: int | None = None  # bytes not yet read lie before this offset
        self.scanned = 0
        self.carry = b""

    def notice(
        self, agent_id: str, cutoff: datetime.datetime
    ) -> tuple[datetime.datetime, str] | None:
        """The newest notice for ``agent_id`` if the scan reaches it before ``cutoff``."""
        slack = datetime.timedelta(seconds=_NOTICE_SLACK_S)
        while agent_id not in self.found and not self.done:
            if self.oldest is not None and self.oldest < cutoff - slack:
                break  # everything newer than the cutoff has been read
            self._step()
        return self.found.get(agent_id)

    def _step(self) -> None:
        _time_left()
        _require_regular(self.path)
        if self.end is None:
            self.end = self.path.stat().st_size
        if self.end <= 0 or self.scanned >= _NOTICE_SCAN_MAX:
            self.done = True
            return
        start = max(0, self.end - _NOTICE_CHUNK)
        self.scanned += self.end - start
        with open(self.path, "rb") as f:
            f.seek(start)
            chunk = f.read(self.end - start) + self.carry
        lines = chunk.split(b"\n")
        self.carry = lines.pop(0) if start > 0 else b""  # the cut landed mid-line
        self.end = start
        if start == 0:
            self.done = True
        for raw in reversed(lines):
            stamp = _STAMP.search(raw)
            when = _when(stamp.group(1).decode()) if stamp else None
            if when is not None and (self.oldest is None or when < self.oldest):
                self.oldest = when
            if b"task-notification" not in raw or b'"queue-operation"' not in raw:
                continue
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(line, dict):
                continue
            if line.get("type") != "queue-operation" or line.get("operation") != "enqueue":
                continue
            content = line.get("content")
            head = _NOTICE_HEAD.match(content) if isinstance(content, str) else None
            at = _when(line.get("timestamp"))
            if head is None or at is None:
                continue
            before = re.split(r"<summary>|<result>", content, maxsplit=1)[0]
            status = _NOTICE_STATUS.search(before)
            known = self.found.get(head.group(1))
            if status and (known is None or at > known[0]):
                self.found[head.group(1)] = (at, status.group(1))


_NOTICE_SCANS: dict[str, _NoticeScan] = {}


#: The one record type Claude Code writes with no ``timestamp`` key: the first line of a
#: forked run, pointing at its parent's context (MEASURED 2026-12-16: 30 of 1,028,207
#: subagent record lines had none, all this type, each at line 0; none was unreadable,
#: naive or unparseable).
_UNTIMED_TYPE = "fork-context-ref"


def _newest_record(path: Path) -> datetime.datetime | None:
    """The latest ``timestamp`` among the run's tail records, of any type: a resume writes
    a user record before any new assistant record, and it must count.

    None when any tail record's time cannot be read: a line that does not parse (one
    still being written belongs to a run that has not finished), or a missing, unreadable
    or naive stamp on any record but an untimed ``fork-context-ref``. Skipping such a
    record could leave the cutoff before it, and let an older notice count."""
    _require_regular(path)
    size = path.stat().st_size
    with open(path, "rb") as f:
        f.seek(max(0, size - _TAIL_MAX))
        chunk = f.read()
    lines = chunk.split(b"\n")
    if size > _TAIL_MAX:
        lines = lines[1:]
    newest = None
    for raw in lines:
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(record, dict):
            return None
        when = _when(record.get("timestamp"))
        if when is None:
            if record.get("type") == _UNTIMED_TYPE and "timestamp" not in record:
                continue
            return None
        if newest is None or when > newest:
            newest = when
    return newest


def _run_ended(transcript: Path, message: dict | None, parent: str | None) -> bool:
    """Whether the run at ``transcript`` finished (#4921).

    `_finished` first. A final line whose ``stop_reason`` KEY is present with value null
    and whose model is real then counts only when the parent transcript holds the
    harness's completion notice for this run with status ``completed``, written at or
    after the run's newest record. No notice, failed/killed/stopped, an older notice (a
    resumed run, running again), a missing timestamp, or a scan that ran out reads as
    unfinished, as before. A renamed key is left to the format tripwire.
    """
    if _finished(message):
        return True
    if not isinstance(message, dict) or "stop_reason" not in message:
        return False
    if message["stop_reason"] is not None or message.get("model") in (None, "<synthetic>"):
        return False
    if not parent or not transcript.name.startswith("agent-"):
        return False
    agent_id = transcript.name[len("agent-") : -len(".jsonl")]
    cutoff = _newest_record(transcript)
    if cutoff is None:
        return False
    scan = _NOTICE_SCANS.get(parent)
    if scan is None:
        scan = _NOTICE_SCANS[parent] = _NoticeScan(Path(parent))
    try:
        notice = scan.notice(agent_id, cutoff)
    except (OSError, ArithmeticError):  # an out-of-range stamp: unread, not finished
        return False
    return notice is not None and notice[1] == "completed" and notice[0] >= cutoff


def _is_reviewer(agent_type: str, prompt: str) -> bool:
    if agent_type in _REVIEWER_TYPES:
        return True
    return agent_type == "general-purpose" and _CODE_REVIEW_RECIPE.match(prompt) is not None


def _tied(
    first: dict, prompt: str, head, checkout, worktree, remotes, base_branch, others=NO_OTHERS
) -> tuple[bool, bool]:
    """``(today, clears)`` for a run whose first record is ``first`` (#5240,
    ``pr_review_tie.tie``): a run tied today holds what it found; only one that also
    ``clears`` counts as this branch's review or clears a hold."""
    return tie(first, prompt, head, checkout, worktree, remotes, base_branch, others)


def has_reviewer_evidence(
    transcript_path: str,
    head: str,
    checkout: str | None,
    worktree: str | None,
    remotes: frozenset[str] = frozenset(),
    base_branch: str | None = None,
    others: Others = NO_OTHERS,
) -> bool:
    """Whether a reviewer of this session finished a run tied to ``head``: one that
    ``clears`` (#5240), since a review of another worktree is not this branch's.

    Raises :class:`_Unverifiable` when the session's records cannot be read, or none of
    them carries a field this reads, which is what a Claude Code format change looks like:
    "no review" would send the session to run a reviewer that could never clear it. A
    session with no subagents simply has none: the directory is created lazily.
    """
    if not transcript_path or not transcript_path.endswith(".jsonl"):
        raise _RecordsUnreadable("the hook payload names no session transcript")
    if not Path(transcript_path).exists():
        raise _RecordsUnreadable("the session transcript is not on disk")
    agents = Path(transcript_path[: -len(".jsonl")]) / "subagents"
    if not agents.is_dir():
        return False
    try:
        metas = sorted(
            agents.glob("agent-*.meta.json"), key=lambda p: p.stat().st_mtime, reverse=True
        )
    except OSError as exc:
        raise _RecordsUnreadable(
            f"the subagent records could not be listed ({type(exc).__name__})"
        ) from exc
    typed = candidates = readable = ended = keyed = 0
    for meta in metas:
        _time_left()
        try:
            _require_regular(meta)
            with open(meta) as f:
                agent_type = json.loads(f.read(_META_MAX)).get("agentType")
            if not isinstance(agent_type, str):
                continue
            typed += 1
            if agent_type not in _REVIEWER_TYPES and agent_type != "general-purpose":
                continue
            candidates += 1
            transcript = meta.with_name(meta.name[: -len(".meta.json")] + ".jsonl")
            first = _first_line(transcript)
            if first.get("gitBranch") or first.get("cwd"):
                readable += 1
            prompt = _prompt_text(first)
            if not _is_reviewer(agent_type, prompt):
                continue
            if not _tied(first, prompt, head, checkout, worktree, remotes, base_branch, others)[1]:
                continue
            message = _final_message(transcript)
            if message is not None:
                ended += 1
                keyed += "stop_reason" in message
            if _run_ended(transcript, message, transcript_path):
                return True
        except (OSError, ValueError, AttributeError, TypeError):
            continue  # one unreadable record is not evidence either way; the rest still count
    if metas and not typed:
        raise _RecordsUnreadable("no subagent record carries a readable agent type")
    if candidates and not readable:
        raise _RecordsUnreadable("no subagent record carries a readable branch or directory")
    if ended and not keyed:
        raise _RecordsUnreadable("no subagent record says how its run ended")
    return False


class SpecState(NamedTuple):
    """What this session's spec-named reviews say, per spec file name."""

    verdicts: dict[str, tuple[str, list[str]]]  # name -> (CLEAN|CONTRADICTS, Contradicts lines)
    unreadable: frozenset[str]  # named in a prompt; the newest such run printed no verdict
    spec_named: bool  # any run named a spec or gave a verdict naming one
    malformed: bool = False  # AM-28: the newest such run's verdict line could not be read


def _spec_name(word: str) -> str | None:
    """A verdict's or a `Spec:` line's spec name: its basename, ending in `.md`."""
    name = os.path.basename(word.strip("`'\"").rstrip(".,;:!?)`'\""))
    return name if name.endswith(".md") and name != ".md" else None


def _named_spec(word: str) -> str | None:
    """The spec a verdict or a `Spec:` line names: a `.md` basename, or a bare name whose
    `<name>.md` exists in the install's spec folder (AM-26, AM-35), so a `Spec: <slug> T-<n>`
    slice line (piv-slice-epic) is not read as a spec. Reviewers drop the `.md` about half
    the time (2 of 4 measured runs)."""
    word = word.strip("`'\"").rstrip(".,;:!?)`'\"")
    if word.endswith(".md"):
        return _spec_name(word)
    name = _spec_name(word + ".md")
    home = os.environ.get("GENESIS_HOME") or "~/.genesis"
    folder = os.path.join(os.path.expanduser(home), "output", "specs")
    return name if name and os.path.isfile(os.path.join(folder, name)) else None


def _verdict(text: str) -> tuple[str, str | None] | None:
    """``(CLEAN|CONTRADICTS|NOT GIVEN, spec name)`` from the last non-empty line, or None."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    last = lines[-1].removeprefix("**").removesuffix("**").strip()
    match = _VERDICT.fullmatch(last)
    if match is None:
        return None
    grade = match.group(1).upper()
    if grade == "NOT GIVEN":
        return grade, _named_spec(match.group(2)) if match.group(2) else None
    name = _named_spec(match.group(2) or "")
    return (grade, name) if name else None


def _spec_folders() -> tuple[str, ...]:
    """The spellings of the install's spec folder a prompt may use."""
    home = os.environ.get("GENESIS_HOME") or "~/.genesis"
    folder = os.path.join(os.path.expanduser(home), "output", "specs")
    spellings = {folder, "$GENESIS_HOME/output/specs", "${GENESIS_HOME}/output/specs"}
    user = os.path.expanduser("~")
    if folder.startswith(user + "/"):
        spellings.add("~" + folder[len(user) :])
    return tuple(sorted(spellings))


def _prompt_specs(prompt: str) -> frozenset[str]:
    """The spec files a reviewer's first prompt names under the spec folder."""
    folders = tuple(folder + "/" for folder in _spec_folders())
    names = set()
    for word in _PROMPT_SPLIT.split(prompt):
        for folder in folders:
            at = word.find(folder)  # also inside `@path`, `**path**`, `file://path`
            match = _SPEC_TAIL.match(word, at + len(folder)) if at >= 0 else None
            if match:
                names.add(os.path.basename(match.group(1)))
    return frozenset(names)


def _message_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return "\n".join(
        str(b.get("text") or "")
        for b in content or []
        if isinstance(b, dict) and b.get("type") == "text"
    )


def spec_check_state(
    transcript_path: str,
    head: str,
    checkout: str | None,
    worktree: str | None,
    remotes: frozenset[str] = frozenset(),
    base_branch: str | None = None,
    *,
    tied_only: bool = True,
    newest_wins: bool = False,
    here_only: bool = False,
    others: Others = NO_OTHERS,
) -> SpecState:
    """The `Spec check:` verdicts of this session's finished, tied `genesis-architect` runs.

    Runs count in the order they ended (their transcript's modification time). For each
    spec name the newest CLEAN or CONTRADICTS verdict holds, except that a CONTRADICTS is
    replaced only by a run whose prompt names this branch or worktree (AM-23); NOT GIVEN,
    and a run that named no spec and printed no verdict, change nothing. A run whose first
    prompt names a spec in the install's spec folder and whose last line is no valid
    verdict leaves that name unreadable until a newer run's verdict names it, or a newer
    run whose prompt names it prints any valid verdict (AM-24). Only the agent type is
    read before a run is ruled out, so other agents' large transcripts are never read.
    ``tied_only=False`` reads every finished architect run, for a create whose branch
    could not be established.

    #5240 (D5, D11): a run tied only by the old rule (another worktree first, or only
    another branch named) is still read, in the same time-ordered pass, but applies only
    holds: its unverified names, its malformed line, ``spec_named`` and a CONTRADICTS. It
    never sets a CLEAN, resets ``malformed`` or removes an unverified name.
    """
    empty = SpecState({}, frozenset(), False, False)
    if not transcript_path or not transcript_path.endswith(".jsonl"):
        return empty  # has_reviewer_evidence has already refused this
    agents = Path(transcript_path[: -len(".jsonl")]) / "subagents"
    if not agents.is_dir():
        return empty
    try:
        metas = list(agents.glob("agent-*.meta.json"))
    except OSError as exc:
        raise _RecordsUnreadable(
            f"the subagent records could not be listed ({type(exc).__name__})"
        ) from exc
    runs = []
    for meta in metas:
        _time_left()
        try:
            _require_regular(meta)
            with open(meta) as f:
                if json.loads(f.read(_META_MAX)).get("agentType") != _ARCHITECT:
                    continue
        except (OSError, ValueError, AttributeError, TypeError):
            continue  # not known to be an architect run
        transcript = meta.with_name(meta.name[: -len(".meta.json")] + ".jsonl")
        try:
            first = _first_line(transcript)
            prompt = _prompt_text(first)
            today, clears = _tied(
                first, prompt, head, checkout, worktree, remotes, base_branch, others
            )
            if tied_only and not today:
                continue
            clears = clears or not tied_only  # the fallback reads every run, unchanged
            message = _final_message(transcript)
            if not _run_ended(transcript, message, transcript_path):
                continue
            words = _prompt_words(prompt)
            try:
                here = bool(
                    (head and _branch_is_distinctive(head) and _branch_named(words, head, remotes))
                    or (
                        checkout
                        and worktree
                        and names_this_worktree(
                            words, _path_words(prompt), checkout, worktree, others
                        )
                    )
                )
            except (ValueError, TypeError, OSError, LookupError, AttributeError):
                # As `tie`: an error reads as not naming this branch, so the record is still
                # read for its holds (the here-only pass skips it, as any such run).
                here = False
            if here_only and not here:
                continue  # #5229: only reviews whose prompt names this branch or worktree
            runs.append((transcript.stat().st_mtime, prompt, _message_text(message), here, clears))
        except (OSError, ValueError, AttributeError, TypeError):
            continue  # one unreadable record is not evidence either way (AM-32)
    verdicts: dict[str, tuple[str, list[str]]] = {}
    unreadable: set[str] = set()
    named = False
    malformed = False
    for _ended, prompt, text, here, clears in sorted(runs, key=lambda run: run[0]):
        specs = _prompt_specs(prompt)
        verdict = _verdict(text)
        named = named or bool(specs)
        if verdict is None:
            unreadable |= specs
            # AM-28: a verdict line that does not parse. One whose prompt names its
            # specs is already scoped to them through `unreadable` (#5229).
            if "spec check:" in text.lower() and not specs:
                malformed = True
            continue
        grade, name = verdict
        if clears:
            malformed = False  # AM-28: a newer valid verdict
            unreadable -= specs  # AM-24: a valid verdict answers every spec its prompt names
        if name is None:
            continue
        named = True
        if clears:
            unreadable.discard(name)
        if grade == "NOT GIVEN" or (grade == "CLEAN" and not clears):
            continue  # #5240: a run of another worktree supplies no clearing verdict
        replaces = (here and clears) or newest_wins
        if grade == "CLEAN" and not replaces and verdicts.get(name, ("",))[0] == "CONTRADICTS":
            continue  # AM-23: a run that may have read another diff does not clear it
        lines = [ln.strip() for ln in text.splitlines() if _CONTRADICTS_LINE.match(ln.strip())]
        older_grade, older = verdicts.get(name, ("", []))
        if grade == "CONTRADICTS" and not clears and older_grade == "CONTRADICTS":
            lines = list(dict.fromkeys([*lines, *older]))  # it must not hide a tied run's
        verdicts[name] = (grade, lines if grade == "CONTRADICTS" else [])
    return SpecState(verdicts, frozenset(unreadable), named, malformed)


def _body_specs(body: str, known=()) -> list[str]:
    """Every spec a PR body's `Spec:` lines name, in order (#5229, AM-1, AM-3).

    The first as `_body_spec` reads it, plus each further `.md` word on a `Spec:` line
    that is a reviewed name (in ``known``: a verdict, or a name left unverified) or a
    file in the spec folder, and is not a report of a spec already named: a report or
    plan path written on the line is not owed here, and a reviewed report-shaped name
    is owed through its spec's family instead."""
    first = _body_spec(body)
    if first is None:
        return []
    home = os.environ.get("GENESIS_HOME") or "~/.genesis"
    folder = os.path.join(os.path.expanduser(home), "output", "specs")
    names, seen = [first], {first}
    for match in _BODY_SPEC.finditer(body):
        line_end = body.find("\n", match.start(1))
        rest = body[match.start(1) : None if line_end < 0 else line_end]
        for word in re.split(r"[\s,]+", rest):
            word = word.strip("`'\"(").rstrip(".,;:!?)`'\"")
            name = _spec_name(word) if word.endswith(".md") else None
            if (
                name
                and name not in seen
                and (name in known or os.path.isfile(os.path.join(folder, name)))
                # A report-shaped name is still owed when reviewed: it is in the named
                # spec's family, which `_spec_verdict` owes (AM-3).
                and not any(_of_spec(name, n) for n in names)
            ):
                seen.add(name)
                names.append(name)
    return names


def _body_spec(body: str) -> str | None:
    """The spec a PR body's first spec-naming `Spec:` line names, normalized as a verdict's is."""
    for match in _BODY_SPEC.finditer(body):
        name = _named_spec(match.group(1))
        if name:
            return name
    return None


class _CreateFlags(NamedTuple):
    repo: str | None
    head: str | None
    dry_run: bool
    unknown: bool  # a token no table knows, or an expansion: nothing read after it holds
    #: ``(name, value)`` of each body option in argv order, the shape ``pr_body_reader.body``
    #: takes: read here so `-db x` is `-d -b x`, as gh reads it.
    bodies: tuple[tuple[str, str], ...] = ()


def _option_parts(tok: str, values: frozenset[str]) -> list[tuple[str, str | None]]:
    """``(name, glued value)`` for each option in a token, pflag's way.

    ``-dRo/r`` is ``-d`` then ``-R o/r``: gh accepts a cluster (measured), and a repo in one
    must not read as no repo. A short gh does not know is kept, so the rest is still read.
    """
    if tok.startswith("--") or len(tok) <= 2:
        return [_gh_option(tok, values)]
    parts: list[tuple[str, str | None]] = []
    for pos in range(1, len(tok)):
        short, rest = f"-{tok[pos]}", tok[pos + 1 :]
        if short in values:
            parts.append((short, rest.removeprefix("=") if rest else None))
            return parts
        if rest.startswith("="):
            parts.append((short, rest[1:]))
            return parts
        parts.append((short, None))
    return parts


def _create_flags(argv: list[str], *, has_heredoc: bool = False) -> _CreateFlags:
    """The options of a create, read as gh reads them: a flag's VALUE is not a flag.

    ``--title "-Ra/b"`` names no repo and ``--body --dry-run`` is a body. gh applies the
    leaf command's table at every position (measured with `gh --search --repo=x pr list`),
    so one table covers the whole command, last value winning. A bare word is skipped unless
    it is an expansion, which may carry options. A literal one is gh's own error, and the
    parser splits a body like `--body "$(cat <<'EOF' ...)"` into loose words whenever the text
    holds quotes (18 of 348 real creates), so refusing those would stop ordinary PRs. For the
    same reason a word in a command with a heredoc is not read as an expansion.
    """
    row_values, row_bools = _GH_FLAG_TABLE[("pr", "create")]
    repo = head = None
    dry_run = unknown = False
    bodies: list[tuple[str, str]] = []
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            unknown = True
            break
        if not tok.startswith("-") or tok == "-":
            unknown = unknown or (not has_heredoc and tok[:1] in ("$", "`"))
            i += 1
            continue
        step = 1
        for name, glued in _option_parts(tok, row_values):
            if name in row_values:
                value = glued
                if value is None:
                    value = argv[i + 1] if i + 1 < len(argv) else ""
                    step = 2
                if name in ("-R", "--repo"):
                    repo = value
                elif name in ("-H", "--head"):
                    head = value
                elif name in _BODY_OPTIONS:
                    bodies.append((name, value))
            elif name in row_bools:
                # pflag: `--dry-run=false` is a real create, and only a true value skips it.
                if name == "--dry-run":
                    dry_run = glued is None or glued.casefold() in ("true", "t", "1")
            else:
                unknown = True
        i += step
    return _CreateFlags(repo, head, dry_run, unknown, tuple(bodies))


def _create_segments(segs: list) -> list:
    return [
        s
        for s in segs
        if gh_pr_subcommand(s.argv) in ("create", "new")
        and not gh_requests_help(s.argv)
        and not _create_flags(s.argv).dry_run
    ]


def _identity_is_public(identity: tuple[str, str], canonical: str) -> bool:
    """`www.github.com` and `ssh.github.com` reach the same repo through gh (measured)."""
    host, repo = identity
    return (host == "github.com" or host.endswith(".github.com")) and repo == canonical.casefold()


def _repo_is_public(guard, value: str, canonical: str) -> bool:
    """Whether a repo selector names the public repo, in any spelling gh accepts."""
    # gh reads `<url>?x=1` and `<url>#f` as the same repo (measured); the identity below does
    # not. An expansion or glob is not yet the value the shell will pass.
    if not value.strip() or re.search(r"[$`?#{}*\[~]", value):
        raise _Unverifiable("the repository selector is not a plain repository name")
    identity = guard._repo_identity_from_url(value)  # a URL, scp form or host-qualified path
    if identity is not None:
        return _identity_is_public(identity, canonical)
    normalized = guard._normalize_repo(value)
    if normalized is None:
        raise _Unverifiable("the repository selector could not be read")
    return normalized.casefold() == canonical.casefold()


def _fetch_rows(listing: str) -> list[list[str]]:
    """`git remote -v` rows gh reads: the fetch URL (measured with a differing push URL)."""
    return [w for w in map(str.split, listing.splitlines()) if w[2:3] == ["(fetch)"]]


def _stored_default(guard, listing: str, cwd) -> list[tuple[str, str]] | None:
    """What `gh repo set-default` stored, which gh prefers over every remote; None if nothing.

    ``remote.<name>.gh-resolved`` is `base` (that remote's own repo) or `owner/repo` on that
    remote's host (measured). gh skips a remote on a host it has no login for, so a row it
    might skip leaves the answer to the remotes. gh's order among unset remotes is not
    modelled, for the same reason: a local sort would fail open.
    """
    urls = {w[0]: w[1] for w in _fetch_rows(listing)}
    rows = (_git(cwd, "config", "--get-regexp", r"^remote\..*\.gh-resolved$") or "").splitlines()
    found = []
    for row in rows:
        key, _, value = row.partition(" ")
        remote = key.removeprefix("remote.").removesuffix(".gh-resolved")
        identity = guard._repo_identity_from_url(urls.get(remote, ""))
        if identity is None or not (
            identity[0] == "github.com" or identity[0].endswith(".github.com")
        ):
            return None
        stored = value.strip()
        if not stored:
            continue
        found.append(identity if stored == "base" else (identity[0], stored.casefold()))
    return found or None


def _on_github(identity: tuple[str, str]) -> bool:
    return identity[0] == "github.com" or identity[0].endswith(".github.com")


def _other_scope(slugs: list[str]) -> str:
    """``"other"`` when any of these GitHub repositories is proven not Genesis's, else
    ``"out"``: an own or unclassifiable repository, or a same-named one under another owner
    (``public`` here, which AM-4 keeps out), is out of scope as before (spec AM-3)."""
    try:
        import repo_scope  # noqa: PLC0415
    except _BudgetSpent:  # the alarm landed during the import: "could not verify"
        raise
    except Exception:  # noqa: BLE001 — an unreadable classifier leaves today's scope
        return "out"
    found = False
    for slug in slugs:
        _time_left()  # the alarm is one-shot: never start another config read past it
        if repo_scope.classify_slug(slug) == "other":
            found = True
            break
    # The classifier swallows its own read errors as `unknown`, an alarm that fired
    # during its config read included, so a spent budget is checked here rather
    # than read as "out" (W3: a spent budget is "could not verify").
    _time_left()
    return "other" if found else "out"


def _selector_scope(guard, value: str) -> str:
    """The scope of a repo selector that does not name the public repo."""
    identity = guard._repo_identity_from_url(value)
    if identity is not None:
        return _other_scope([identity[1]]) if _on_github(identity) else "out"
    # A hostless `owner/repo` targets GH_HOST when it is set (`gh help environment`),
    # and a host other than GitHub.com stays out of scope.
    host = (os.environ.get("GH_HOST") or "").strip().casefold().removesuffix(":443")
    host = host or "github.com"
    if not _on_github((host, "")):
        return "out"
    normalized = guard._normalize_repo(value)
    return _other_scope([normalized]) if normalized else "out"


def _target_scope(
    guard, flags: _CreateFlags, cmd: str, cwd, canonical: str, *, retargeted: bool
) -> str:
    """``"public"``, ``"other"`` (both gated) or ``"out"``; raises ``_Unverifiable``."""
    if flags.repo is not None:
        if _repo_is_public(guard, flags.repo, canonical):
            return "public"
        return _selector_scope(guard, flags.repo)
    if _SETS_GH_REPO.search(_QUOTED.sub("", cmd)) or _QUOTED_GH_REPO.search(cmd):
        raise _Unverifiable("GH_REPO is changed in the command")
    if os.environ.get("GH_REPO"):
        if _repo_is_public(guard, os.environ["GH_REPO"], canonical):
            return "public"
        return _selector_scope(guard, os.environ["GH_REPO"])
    if cwd is guard._CWD_UNKNOWN or cwd is None:
        raise _Unverifiable("the directory this command runs in could not be resolved")
    listing = _remotes(cwd)
    default = _stored_default(guard, listing, cwd)
    if default is not None and not retargeted:
        if any(_identity_is_public(i, canonical) for i in default):
            return "public"
        return _other_scope([repo for _, repo in default])  # every row is on GitHub
    # By URL: a remote configured with none (say in global config) lists its name alone.
    urls = [w[1] for w in _fetch_rows(listing)]
    identities = [i for i in map(guard._repo_identity_from_url, urls) if i is not None]
    if any(_identity_is_public(i, canonical) for i in identities):
        return "public"
    # gh follows an ssh alias from ~/.ssh/config to github.com (measured), so a remote with
    # this repo's name on a host it does not recognise is unproven either way.
    if any(repo == canonical.casefold() for _, repo in identities):
        raise _Unverifiable("a remote has this repository's name on a host that may be an alias")
    if retargeted:  # read before the step ran, so "another repo" may no longer hold
        raise _Unverifiable("an earlier step may change which repository this is")
    return _other_scope([repo for host, repo in identities if _on_github((host, repo))])


def _git_step_only_reads(argv: list[str]) -> bool:
    """`git remote -v`, `git branch --show-current` and `git config <key>` change nothing."""
    i = git_subcommand_index(argv)
    if i is None:
        return False
    rest = argv[i + 1 :]
    if argv[i] == "remote":
        return all(w in ("-v", "--verbose") for w in rest)
    if argv[i] == "branch":
        return rest in ([], ["--show-current"], ["--list"])
    if argv[i] == "config":
        return len(rest) == 1 and not rest[0].startswith("-") or rest[:1] in (["--get"], ["--list"])
    return False


def _directory_untracked(guard, segs: list, seg) -> bool:
    """Whether a step changes directory in a way ``_effective_cwd`` does not follow.

    `if cd x`, `command cd x`, `pushd x`: the parser sees them, but only a segment that is
    exactly `cd <path>` moves the directory it reports, and `env -C` runs this one elsewhere.
    """
    if _ENV_CHDIR.search(_QUOTED.sub("", seg.raw)):
        return True
    for earlier in segs:
        if earlier is seg:
            return False
        if earlier.exe in _DIRECTORY_STEPS and guard._cd_target(earlier.raw) is None:
            return True
    return False


def _cd_may_not_have_run(segs: list, seg) -> bool:
    """A `cd` after the first step may not run: it can be conditional, follow a `cd`
    that failed (`cd a && cd b`), or be text in a heredoc body. Only a first-step `cd`
    is certain, and a missing target there fails the directory read itself. A `cd`
    after the create does not count."""
    for i, earlier in enumerate(segs):
        if earlier is seg:
            return False
        if i and earlier.exe == "cd":
            return True
    return False


def _skipped_cd_dirs(guard, segs: list, seg, cmd: str, payload) -> list:
    """The directory in effect just before each `cd` that may not run: where gh runs
    if that `cd` is skipped. Unresolvable ones come back as ``_CWD_UNKNOWN``, and so do
    two cases ``_effective_cwd`` cannot answer: a repeated `cd` (it looks a segment up by
    its text, so the first occurrence wins), and a relative `cd` after a skippable one
    (it resolves against a directory that depends on whether the earlier one ran)."""
    skippable, dirs, seen = False, [], set()
    for i, earlier in enumerate(segs):
        if earlier is seg:
            break
        repeated = earlier.raw in seen
        seen.add(earlier.raw)
        if earlier.exe != "cd" or i == 0:  # a first-step `cd` always runs
            continue
        target = guard._cd_target(earlier.raw)
        relative = isinstance(target, str) and not os.path.isabs(os.path.expanduser(target))
        if repeated or (skippable and relative):
            dirs.append(guard._CWD_UNKNOWN)
        else:
            dirs.append(guard._effective_cwd(cmd, payload, earlier))
        skippable = True
    return dirs


def _retargeted_before(segs: list, seg) -> bool:
    """Whether an earlier step of this command may change which repository a create reaches."""
    for earlier in segs:
        if earlier is seg:
            return False
        if _git_step_only_reads(earlier.argv):
            continue
        if earlier.exe == "git" and git_subcommand(earlier.argv) in _RETARGETING_GIT:
            return True
        if earlier.exe == "gh" and earlier.argv[1:2] == ["repo"]:
            return True
    return False


def _moved_before(segs: list, seg) -> bool:
    """Whether an earlier step of this command may change the branch or directory.

    The branch is read before the command runs, so after one of these it is stale. `cd`
    is not here because ``_effective_cwd`` follows it. A script cannot be told from a
    heredoc line, so it is not here either: see NOT COVERED.
    """
    for earlier in segs:
        if earlier is seg:
            return False
        if _git_step_only_reads(earlier.argv):
            continue
        if earlier.exe == "git" and git_subcommand(earlier.argv) not in _STILL_ON_BRANCH_GIT:
            return True
        if gh_pr_subcommand(earlier.argv) == "checkout":
            return True
        if earlier.exe == "gh" and earlier.argv[1:3] == ["repo", "clone"]:
            return True
    return False


#: Each list read this hook call, per directory and command (D13): its text, None for a
#: nonzero exit, or the plain `_Unverifiable` it raised, which every reader raises again.
#: Reset in `main`. A spent budget is never stored: it raises wherever it lands.
_lists: dict[tuple[str, ...], object] = {}


def _git_cached(cwd, *args: str) -> str | None:
    """``_git``, read once per directory for every create in the command."""
    key = (str(cwd), *args)
    if key not in _lists:
        try:
            _lists[key] = _git(cwd, *args)
        except (_BudgetSpent, _RecordsUnreadable):
            raise
        except _Unverifiable as exc:
            _lists[key] = exc
    found = _lists[key]
    if isinstance(found, _Unverifiable):
        raise found
    return found  # type: ignore[return-value]


def _read_list(cwd, *args: str) -> tuple[str | None, str | None]:
    """``(text, why it could not be read)`` for one of the other-names lists (D4)."""
    try:
        text = _git_cached(cwd, *args)
    except (_BudgetSpent, _RecordsUnreadable):
        raise
    except _Unverifiable as exc:
        _time_left()  # a timeout the budget cut short is the budget's (AM-25)
        return None, str(exc)
    return (text, None) if text is not None else (None, "git answered no")


def _other_names(cwd, remotes: frozenset[str]) -> tuple[Others, str]:
    """This directory's worktrees and branches (D2, D3), and a note when a list could not
    be read: that list stays empty, so runs tie by it as before #5240 (D4)."""
    listing, why_worktrees = _read_list(cwd, "worktree", "list", "--porcelain")
    parsed = parse_worktrees(listing) if listing is not None else None
    if listing is not None and parsed is None:
        why_worktrees = "it could not be parsed"
    refs, why_refs = _read_list(
        cwd, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes"
    )
    main, linked = parsed or (None, {})
    branches = parse_refs(refs, remotes) if refs is not None else frozenset()
    failed = [
        f"{what}: {why}"
        for what, why in (("worktree list", why_worktrees), ("branch list", why_refs))
        if why
    ]
    others = others_from(main, linked, branches)
    if not failed:
        return others, ""
    return others, (
        "NOTE: the check for a review that names another branch or worktree did not run "
        f"({'; '.join(failed)}), so reviews were tied by that list as before."
    )


def _linked_worktree_holding(cwd, head: str) -> str | None:
    """The linked worktree that has ``head`` checked out. The first entry is the main one."""
    listing = _git_cached(cwd, "worktree", "list", "--porcelain") or ""
    for entry in listing.split("\n\n")[1:]:
        lines = entry.splitlines()
        if lines and f"branch refs/heads/{head}" in lines:
            return lines[0].removeprefix("worktree ")
    return None


def _default_branch(cwd) -> str | None:
    """origin's default branch, else what the main checkout holds: the first worktree."""
    remote_head = _git(cwd, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if remote_head:
        return remote_head.removeprefix("origin/")
    listing = _git_cached(cwd, "worktree", "list", "--porcelain") or ""
    for line in listing.split("\n\n")[0].splitlines():
        if line.startswith("branch refs/heads/"):
            return line.removeprefix("branch refs/heads/")
    return None


def _branch_context(flags: _CreateFlags, cwd) -> tuple[str, str | None, str | None]:
    """``(head branch, directory that identifies it, linked worktree name)``; raises when unknowable."""
    raw_head = flags.head
    if raw_head is not None and ("$" in raw_head or "`" in raw_head or not raw_head):
        raise _Unverifiable("the --head value is not a literal branch")
    current = _git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD")
    head = raw_head.rsplit(":", 1)[-1] if raw_head else current
    if not head:
        raise _Unverifiable("the branch could not be read")
    checkout = _git(cwd, "rev-parse", "--show-toplevel")
    worktree = None
    if checkout:
        git_dir = _git(cwd, "rev-parse", "--absolute-git-dir")
        common = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
        # A linked worktree's directory identifies this work. The main checkout's does
        # not: "genesis" is in nearly every prompt, and every session starts there.
        if git_dir and common and git_dir != common:
            worktree = os.path.basename(checkout)
    # A directory, or its name, says which branch a reviewer read only when it holds that
    # branch: a review of this worktree says nothing about an unrelated --head.
    if head != current:
        held = _linked_worktree_holding(cwd, head)
        return head, held, os.path.basename(held) if held else None
    return head, checkout if worktree else None, worktree


def _create_body(cmd: str, segs: list, seg, cwd) -> str | None:
    """The body this create publishes, by ``pr_body_reader``'s rules, or None (unknown).

    A quoted heredoc is cut out and the command parsed again, as the issue gate does; the
    create is the same one by its place among the command's creates."""
    excised = excise_data_heredoc(cmd)
    heredoc = None
    if excised is not None:
        text, heredoc = excised
        parsed, blind = analyze_checked(text)
        if blind is not None or not parsed:
            return None
    else:
        parsed = segs
    before, after = _create_segments(segs), _create_segments(parsed)
    nth = next((i for i, s in enumerate(before) if s is seg), None)
    if nth is None or len(before) != len(after):
        return None
    create = after[nth]
    k = next(i for i, s in enumerate(parsed) if s is create)
    opts = list(_create_flags(create.argv).bodies)
    known = pr_body_reader.cwd_known(parsed, k, cwd)
    found = pr_body_reader.body(opts, k, create, parsed, cmd, known, cwd, heredoc)
    return None if found is None else found[0]


class SpecVerdict(NamedTuple):
    """What a create owes for its spec: a refusal no sigil clears, or departures to approve.

    ``unverified``: the spec check could not be judged for this branch (AM-25), so only
    the owner's ``# departure-approved`` opens it, never ``# pr-review-waived``."""

    refusal: str | None
    contradicts: list[str]
    unverified: bool = False
    held: tuple[str, ...] = ()  # the specs whose CONTRADICTS holds (D6)


#: ``checkout`` for a create whose branch no linked worktree holds (D6).
_NO_CHECKOUT = "none"


def _name_this(head: str, checkout: str | None) -> str:
    """The review a refusal asks for, as #5240's tie reads it (D6, AM-1); "" when the
    checkout is unknown (an early exit), which keeps today's text."""
    if checkout is None:
        return ""
    if checkout != _NO_CHECKOUT:
        return f" Name `{checkout}` as the first worktree path in the reviewer's prompt."
    if _branch_is_distinctive(head):
        return f" Name the branch `{head}` in the reviewer's prompt, and no other worktree's path."
    return (
        f" Run the reviewer from a session on `{head}`, with no worktree path or other branch "
        "name in its prompt."
    )


_UNREADABLE_BODY = (
    "BLOCKED: could not read the PR body: pass it with --body-file or a quoted heredoc. "
    "This session has a spec-named review, so the body's `Spec:` line must be readable."
)


def _no_verdict_refusal(named: str, remedy: str = "") -> str:
    return (
        f"BLOCKED: the PR body says `Spec: {named}`, and no finished `genesis-architect` "
        "review of this branch ends on a `Spec check:` verdict for it. Run "
        f"`genesis-architect` with the spec named, then retry.{remedy}"
    )


def _spec_fallback(transcript: str, body: str | None = None) -> SpecVerdict | None:
    """For a create that could not be judged, for a reason other than the budget (AM-30).

    The branch is unknown here, so only the body's `Spec:` line ties a review to the
    create, and the newest verdict for that spec decides: none refuses, a CONTRADICTS needs
    the departure yes, and a newer run naming it with no valid verdict refuses (AM-34). A body that cannot be read refuses when any finished architect run
    named a spec (AM-33). Otherwise today's answer stands."""
    named = _body_spec(body) if body is not None else None
    if body is not None and named is None:
        return None
    try:
        state = spec_check_state(transcript, "", None, None, tied_only=False, newest_wins=True)
    except _BudgetSpent:
        return SpecVerdict(None, [], True)  # AM-25
    except _Unverifiable:
        if named is None:
            return None  # no Spec: line to check, and the records say nothing either way
        return SpecVerdict(
            f"BLOCKED: could not verify the spec check for `Spec: {named}`: this session's "
            "subagent records could not be listed.",
            [],
        )
    if named is None:  # AM-33: the body could not be read
        return SpecVerdict(_UNREADABLE_BODY, []) if state.spec_named else None
    # AM-34: a newer run naming this spec left no valid verdict (AM-24). The malformed flag is
    # session-wide here, so it would let a review of another branch hold this create.
    if named in state.unreadable:
        return SpecVerdict(
            f"BLOCKED: could not verify the spec check for `Spec: {named}`: a newer "
            "`genesis-architect` review naming it does not end on a valid `Spec check:` "
            "verdict. Re-run it with the spec named; its last line must be the verdict.",
            [],
        )
    grade, lines = state.verdicts.get(named, ("", []))
    if grade == "CONTRADICTS":
        return SpecVerdict(None, lines)
    if grade != "CLEAN":
        return SpecVerdict(_no_verdict_refusal(named), [])
    return None


#: Appended to a hold that comes from a review whose prompt named this branch (#5229):
#: inside that set only a newer such review clears it.
_HERE_ONLY_CLEARS = (
    " It comes from a review whose prompt named this branch or worktree, so only a newer "
    "review whose prompt names this branch or worktree clears it."
)


def _of_spec(name: str, spec: str) -> bool:
    """``name`` is ``spec`` itself or one of its reports (``<stem>.analysis.md``)."""
    stem = spec[: -len(".md")]
    return name == spec or (name.startswith(stem + ".") and name.endswith(".md"))


def _spec_verdict(
    state: SpecState,
    body: str | None,
    here: SpecState | None = None,
    *,
    head: str = "",
    checkout: str | None = None,
) -> SpecVerdict | None:
    """What a create owes for its spec; ``head`` and ``checkout`` (``_judge``'s three
    states) name the review a refusal asks for (D6)."""
    remedy = _name_this(head, checkout)
    # AM-3: a reviewed name is one with a verdict or one a newer run left unverified.
    reviewed = set(state.verdicts) | state.unreadable
    named = _body_specs(body, reviewed) if body is not None else []
    held = None
    if here is not None:
        # A review whose prompt named this branch was about this branch: everything it
        # left (any spec's contradiction, an unverified name, a malformed line) still
        # holds, by the rule a body naming no spec gets, whatever this body names
        # (AM-2). Checked first, so its remedy is the one the session sees (#5229).
        held = _spec_verdict(here, "")
        if held is not None and held.refusal is not None:
            return SpecVerdict(held.refusal + _HERE_ONLY_CLEARS + remedy, [])
    unread = state.unreadable
    if named:  # #5229: a create owes the specs its body names, not every spec
        unread = frozenset(n for n in unread if any(_of_spec(n, x) for x in named))
    if unread:
        names = ", ".join(sorted(unread))
        return SpecVerdict(
            "BLOCKED: could not verify the spec check: re-run `genesis-architect` with the "
            f"spec named ({names}). Its last line must be the `Spec check:` verdict.{remedy}",
            [],
        )
    if state.malformed:
        return SpecVerdict(
            "BLOCKED: could not verify the spec check: a finished `genesis-architect` review's "
            "message mentions `Spec check:` but does not end on a valid verdict. Re-run "
            f"it so it ends on the verdict line.{remedy}",
            [],
        )
    if body is None:
        if state.spec_named:
            return SpecVerdict(_UNREADABLE_BODY, [])
        return None
    held_specs = list(held.held) if held else []
    if named:
        lines, contradicted = [], False
        for x in named:
            if state.verdicts.get(x, ("",))[0] not in ("CLEAN", "CONTRADICTS"):
                return SpecVerdict(_no_verdict_refusal(x, remedy), [])
        for name, (grade, found) in state.verdicts.items():
            # AM-3: every reviewed name in a named spec's family is owed, as D3 owes
            # its could-not-verify names.
            if grade == "CONTRADICTS" and any(_of_spec(name, x) for x in named):
                contradicted = True
                lines += [ln for ln in found if ln not in lines]
                held_specs.append(name)
        lines += [ln for ln in (held.contradicts if held else []) if ln not in lines]
        held_names = tuple(dict.fromkeys(held_specs))
        return SpecVerdict(None, lines, held=held_names) if contradicted or held else None
    lines = [
        ln for grade, found in state.verdicts.values() if grade == "CONTRADICTS" for ln in found
    ]
    lines += [ln for ln in (held.contradicts if held else []) if ln not in lines]
    held_specs += [name for name, (grade, _f) in state.verdicts.items() if grade == "CONTRADICTS"]
    contradicted = any(grade == "CONTRADICTS" for grade, _found in state.verdicts.values())
    held_names = tuple(dict.fromkeys(held_specs))
    return SpecVerdict(None, lines, held=held_names) if contradicted or held else None


def _owner_route(sigil: str) -> str:
    """The owner's decision *sigil* records, named in words with where its syntax lives."""
    return f"the owner's {_OWNER_DECISIONS[sigil]} (build-session skill; logged)"


def _departure_refusal(
    head: str,
    lines: list[str],
    checkout: str | None = None,
    held: tuple[str, ...] = (),
    *,
    owner_absent: bool,
) -> str:
    """A CONTRADICTS refusal. With the owner present it names the owner's
    spec-departure approval as the way through; with none present (``owner_absent``,
    the session cannot get that yes) only the routes the session can take itself."""
    listed = "\n".join(lines) if lines else "(the run graded a contradiction material)"
    first = (
        f"BLOCKED: the spec-named review of '{head}' ends `Spec check: CONTRADICTS`, so its PR "
        f"does not open without the owner's yes. The material lines:\n{listed}\n"
    )
    if checkout == _NO_CHECKOUT and not _branch_is_distinctive(head):
        # AM-1: no review replaces a CONTRADICTS here (AM-23 needs this branch or worktree
        # named, and neither can be), so the owner's yes is the only way through.
        if owner_absent:
            return (
                f"{first}No review can clear it for this branch, and {_NO_OWNER} to "
                "approve the departure: stop and report the material lines."
            )
        return (
            f'{first}Ask the owner about each line as build-session\'s "Building from a spec" '
            "says. No review can clear it for this branch, so the only way through is, on "
            f"the owner's yes to the question prompt, {_owner_route(DEPARTURE_SIGIL)}."
        )
    specs = f" ({', '.join(held)})" if held else ""
    again = (
        f"run `genesis-architect` again with the spec{specs} named and this branch's name or "
        f"worktree path in its prompt (only such a run clears it).{_name_this(head, checkout)}"
    )
    if owner_absent:
        return (
            f"{first}{_NO_OWNER.capitalize()} to approve the departure, so fix "
            f"it and {again} Otherwise stop and report the material lines."
        )
    return (
        f'{first}Ask the owner about each line as build-session\'s "Building from a spec" says, '
        f"record each answer, and {again} Or, when the owner has answered the question prompt "
        f"with a yes, use {_owner_route(DEPARTURE_SIGIL)}."
    )


def _unverified_refusal(head: str, lines: list[str], *, owner_absent: bool) -> str:
    """The spec check could not be read in time. With the owner present the way
    through is both decisions (no review was verified either); with none present,
    a retry."""
    first = (
        f"BLOCKED: could not verify the spec check for '{head}': the session's review records "
        "could not be read within the hook's time budget."
    )
    if owner_absent:
        return f"{first} Retry: {_NO_OWNER} to approve opening it unverified."
    return (
        f"{first} A review waiver alone does not clear this. Retry; or, on the owner's yes "
        f"to a question prompt, use both the owner's {_OWNER_DECISIONS[SIGIL]} and their "
        f"{_OWNER_DECISIONS[DEPARTURE_SIGIL]} (no review could be verified either; "
        "build-session skill; logged)."
    )


def _refusal(
    head: str, reason: str | None, checkout: str | None = None, *, owner_absent: bool
) -> str:
    """No review found, or none could be verified. With the owner present the
    remedy names the owner's PR-review waiver; with none present, only a review."""
    if reason:
        first = f"BLOCKED: could not verify a review of '{head}' before opening its PR: {reason}"
    else:
        first = (
            f"BLOCKED: no independent review of '{head}' found in this session, so its PR does "
            "not open.\nRun /deep-review, or a code-reviewer agent or /code-review from this "
            "branch's checkout, wait for it to finish, then retry. A reviewer started from "
            "elsewhere, or while this session was on another feature branch, must name this "
            "branch or worktree in its prompt, and a review whose first worktree path is "
            f"another worktree's does not count.{_name_this(head, checkout)} A self-review "
            "does not count. If this command only writes text that mentions a create, use the "
            "Write tool: a heredoc body reads as commands here."
        )
    if owner_absent:
        # With a reason, the check itself could not judge (``_judge`` raised; the reason
        # carries its own remedy, usually a command-shape fix): retrying is the route.
        route = "retry" if reason else "run a reviewer agent, then retry"
        return f"{first}\n{_NO_OWNER.capitalize()}: {route}."
    return (
        f"{first}\n"
        "If the owner approves opening it unreviewed, ask in chat; on their yes, use "
        f"{_owner_route(SIGIL)}."
    )


def _judge(
    guard, segs: list, seg, cmd: str, payload: dict, canonical: str
) -> tuple[bool, str, str | None, SpecVerdict | None, str, str | None]:
    """``(needs a yes, head to name, why it could not be verified, what the spec owes,
    a note for the session, the checkout a refusal names)``. The checkout is the path,
    ``_NO_CHECKOUT``, or None when the create exits before its branch is known (D6)."""
    flags = _create_flags(seg.argv, has_heredoc="<<" in seg.raw)
    head = (flags.head or "").rsplit(":", 1)[-1] or "this branch"
    note = ""
    try:
        _time_left()  # a later create in the same command may start past the budget
        if flags.unknown:  # it may have taken the next word, so nothing read after it holds
            raise _Unverifiable("the command has a word or option this check does not know")
        cwd = guard._effective_cwd(cmd, payload, seg)
        _time_left()
        untracked = _directory_untracked(guard, segs, seg)
        if flags.repo is None and untracked:
            raise _Unverifiable("a step changes directory in a way this cannot follow")
        retargeted = _retargeted_before(segs, seg)
        scope = _target_scope(guard, flags, cmd, cwd, canonical, retargeted=retargeted)
        # A skipped `cd` leaves gh in the directory before it, while the scope and head
        # above were read through the `cd`. So unless the repo is named, the create is
        # unverifiable when either side of a `cd` that may not run is gated: the target
        # (not public, since a public target's own head is judged below) or the
        # directory in effect just before any such `cd`.
        named = flags.repo is not None or os.environ.get("GH_REPO")
        if (
            not named
            and _cd_may_not_have_run(segs, seg)
            and (
                scope != "public"
                or any(
                    _target_scope(guard, flags, cmd, d, canonical, retargeted=retargeted) != "out"
                    for d in _skipped_cd_dirs(guard, segs, seg, cmd, payload)
                )
            )
        ):
            raise _Unverifiable(
                "a `cd` after another step may not have run; name --repo and --head"
            )
        if scope == "out":
            return False, head, None, None, "", None
        # A named repo pins the target, never the branch: the head is still read
        # through a `cd` that may not run, and gh would open the branch it was left on.
        if named and flags.head is None and _cd_may_not_have_run(segs, seg):
            raise _Unverifiable(
                "a `cd` after another step may not have run; name the branch with --head"
            )
        if flags.head is None and (untracked or _moved_before(segs, seg)):
            raise _Unverifiable("an earlier step may change the branch; name it with --head")
        if sum(s.raw == seg.raw for s in segs) > 1:  # `_effective_cwd` stops at the first
            raise _Unverifiable("the same create appears twice; run them separately")
        if cwd is guard._CWD_UNKNOWN or cwd is None:
            raise _Unverifiable("the directory this command runs in could not be resolved")
        head, tied_dir, worktree = _branch_context(flags, cwd)
        checkout = tied_dir or _NO_CHECKOUT
        transcript = payload.get("transcript_path") if isinstance(payload, dict) else None
        remotes = frozenset((_git(cwd, "remote") or "").split())
        base = _default_branch(cwd)
        others, note = _other_names(cwd, remotes)
        reviewed = has_reviewer_evidence(
            str(transcript or ""), head, tied_dir, worktree, remotes, base, others
        )
        # Read whether or not a review was found: a waived create still owes its spec.
        state = spec_check_state(
            str(transcript or ""), head, tied_dir, worktree, remotes, base, others=others
        )
        _time_left()
        here = spec_check_state(
            str(transcript or ""),
            head,
            tied_dir,
            worktree,
            remotes,
            base,
            here_only=True,
            others=others,
        )
        body = _create_body(cmd, segs, seg, cwd)
        spec = _spec_verdict(state, body, here, head=head, checkout=checkout)
    except _BudgetSpent as exc:
        return True, head, f"{exc}.\n{exc.remedy}", SpecVerdict(None, [], True), note, None
    except _Unverifiable as exc:
        transcript = payload.get("transcript_path") if isinstance(payload, dict) else None
        return (
            True,
            head,
            f"{exc}.\n{exc.remedy}",
            _spec_fallback(
                str(transcript or ""), _body_best_effort(guard, segs, seg, cmd, payload)
            ),
            note,
            None,
        )
    return not reviewed, head, None, spec, note, checkout


def _body_best_effort(guard, segs: list, seg, cmd: str, payload: dict) -> str | None:
    """The create's body for a create that could not be judged, or None."""
    try:
        cwd = guard._effective_cwd(cmd, payload, seg)
    except _Unverifiable:
        return None
    return _create_body(cmd, segs, seg, cwd if isinstance(cwd, str) else None)


def _head_sha(guard, cmd: str, payload: dict, seg) -> str | None:
    """The commit a waiver covers, for its log row. Never decides anything.

    None for an explicit ``--head``: this directory's HEAD may be another branch's.
    """
    if _create_flags(seg.argv).head is not None:
        return None
    try:
        cwd = guard._effective_cwd(cmd, payload, seg)
        return _git(cwd, "rev-parse", "HEAD") if isinstance(cwd, str) else None
    except _Unverifiable:
        return None


def _tell_session(text: str) -> None:
    """stderr is discarded on exit 0, so a note the session should see goes here."""
    print_json_bounded(
        {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}},
        text_keys=("additionalContext",),
    )


def _note_gate_is_off() -> None:
    """Tell the session when a config that exists declares no public repo.

    A typo there turns this off silently otherwise. A clone with no config stays quiet.
    """
    if not os.path.exists(os.path.expanduser("~/.genesis/config/genesis.yaml")):
        return
    _tell_session(
        "NOTE: genesis.yaml exists but declares no readable github.user and "
        "github.public_repo, so the check that a PR has had a review is OFF "
        "for this create. If this install has a public repo, fix that file."
    )


def _refuse(text: str) -> int:
    """Refuse, and say that a block discards the whole command, as every Bash blocker does."""
    print(text, file=sys.stderr)
    if discarded_write is not None:
        discarded_write.warn()
    return 2


def _judge_in_budget(guard, segs, seg, cmd, payload, canonical):
    """``_judge``, where a budget alarm landing outside its ``try`` still reads as AM-25."""
    try:
        return _judge(guard, segs, seg, cmd, payload, canonical)
    except _BudgetSpent as exc:
        reason = f"{exc}.\n{exc.remedy}"
        return True, "this branch", reason, SpecVerdict(None, [], True), "", None


def _on_budget_alarm(_signum, _frame):
    """W3: a read blocked past the budget ends as "could not verify". It stops an
    interruptible block (a FIFO, a FUSE mount); an uninterruptible (D-state) read is not."""
    raise _BudgetSpent("the check ran past the hook's time budget")


def main() -> int:
    global _deadline
    _deadline = time.monotonic() + _BUDGET_S
    _lists.clear()
    _NOTICE_SCANS.clear()
    payload = read_payload()
    cmd = field(payload, "command")
    if discarded_write is not None:
        discarded_write.remember(cmd)
    if not cmd or not mentions(cmd, _MENTION_GH, _MENTION_CREATE):
        return 0
    segs, blind = analyze_checked(cmd)
    if blind is not None and blind.bounds_induced:
        return 0  # no segments to judge, and the push guard's blind-spot net refuses it
    creates = _create_segments(segs)
    if not creates:
        return 0
    # The guard is 17k lines (0.45 s to import), so only a create pays for it.
    try:
        import git_push_guard as guard  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 — a load failure must not exit 1
        degraded_exit("pr_open_review_gate", gated=_DEGRADED_GATED, exc=exc)
    canonical = guard._canonical_public_repo()
    if not canonical:
        _note_gate_is_off()
        return 0  # no declared public repo: see SCOPE in the module docstring
    if len(creates) > _MAX_CREATES:
        return _refuse(
            f"BLOCKED: could not verify this command: it holds more than {_MAX_CREATES} PR "
            "creates, too many to judge in time. Run them separately."
        )
    waived: list[tuple[str, str | None]] = []
    departed: list[tuple[str, str | None, bool]] = []
    previous = signal.signal(signal.SIGALRM, _on_budget_alarm)
    signal.setitimer(signal.ITIMER_REAL, max(_deadline - time.monotonic(), 0.01))
    try:
        judged = [
            (seg, *_judge_in_budget(guard, segs, seg, cmd, payload, canonical)) for seg in creates
        ]
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    # D4: every create's note, once each; a refusal carries them all, an allowed command
    # prints them with any waiver note.
    seen = list(dict.fromkeys(row[5] for row in judged if row[5]))

    def refuse(text: str) -> int:
        return _refuse("\n".join([text, *seen]))

    for seg, needed, head, reason, spec, _note, checkout in judged:
        if spec is not None and spec.refusal:
            return refuse(spec.refusal)  # no sigil clears it
        if (
            spec is not None
            and spec.unverified
            and not has_trailing_override(seg.raw, DEPARTURE_SIGIL)
        ):
            return refuse(  # AM-25, before the waiver
                _unverified_refusal(head, spec.contradicts, owner_absent=guard._owner_absent())
            )
        if needed:
            if not has_trailing_override(seg.raw, SIGIL):
                return refuse(_refusal(head, reason, checkout, owner_absent=guard._owner_absent()))
            if guard._owner_absent():
                return refuse(
                    f"BLOCKED: `# {SIGIL}` records the owner's yes in chat, and no owner is "
                    "present in this session (a dispatched session or a detached builder) "
                    "to give it. Run a reviewer agent instead."
                )
            waived.append((head, _head_sha(guard, cmd, payload, seg)))
        if spec is not None:  # CONTRADICTS, or unverified: the owner's yes, or another review
            if not has_trailing_override(seg.raw, DEPARTURE_SIGIL):
                return refuse(
                    _departure_refusal(
                        head,
                        spec.contradicts,
                        checkout,
                        spec.held,
                        owner_absent=guard._owner_absent(),
                    )
                )
            if guard._owner_absent():
                return refuse(
                    f"BLOCKED: `# {DEPARTURE_SIGIL}` records the owner's answer to a question "
                    "prompt, and no owner is present in this session (a dispatched session "
                    "or a detached builder) to give it."
                )
            departed.append((head, _head_sha(guard, cmd, payload, seg), spec.unverified))
    # Logged only now: a later create in the same command can still refuse the whole of it.
    session_id = payload.get("session_id") if isinstance(payload, dict) else None
    for _head, sha in waived:
        guard._note_override(SIGIL, waived="pr-open-review", head=sha, session_id=session_id)
    for _head, sha, unverified in departed:
        label = "spec-unverified" if unverified else "spec-departure"  # AM-27
        guard._note_override(DEPARTURE_SIGIL, waived=label, head=sha, session_id=session_id)
    if waived or departed:
        guard._flush_overrides("allowed")
    notes = []
    if waived:
        names = ", ".join(f"'{head}'" for head, _sha in waived)
        notes.append(f"NOTE: opening {names} unreviewed on the owner's yes (logged).")
    if departed:
        names = ", ".join(f"'{head}'" for head, _sha, _unverified in departed)
        notes.append(f"NOTE: opening {names} with a spec departure the owner approved (logged).")
    notes += seen
    if notes:
        _tell_session("\n".join(notes))  # one JSON object: the harness reads one
    return 0


if __name__ == "__main__":
    run_guard(main, "pr_open_review_gate")
