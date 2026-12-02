#!/usr/bin/env python3
"""PreToolUse (Bash): `gh pr create` needs an independent review of the branch first.

The commit gate's marker proves a session wrote an evidence file, not that anyone
else read the change (``review_state.py``: "NOT tamper-proof"). This reads what Claude
Code itself records instead: the session's subagent transcripts. A PR opens when a
reviewer subagent of this session finished a run tied to this branch, or when the
owner said yes in chat and the session added ``# pr-review-waived``.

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
    names; one naming no spec holds every create. Residual: a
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

SCOPE. Only where ``genesis.yaml`` declares a public repo and the create targets it (an
explicit ``--repo`` or ``GH_REPO``, else what `gh repo set-default` stored, else any remote of
the checkout). No declared repo
means out of scope, as for ``_no_pr_block_applies`` and for its reason: a clone that
declares nothing must not be refused. An unreadable ``genesis.yaml`` looks the same, so it
turns this off too, and the session is told. The wiring ships to every clone; this
predicate is what confines it. OUT OF SCOPE IS A POSITIVE ANSWER: another repo named by a
command this can read in full, the stored default or every remote naming another repo, or git
saying this directory is no repository or has no
remote. A target that could not be established is "could not verify", never out of scope.

FAIL DIRECTION. Evidence that cannot be read blocks and says "could not verify", since
failing open would retire the gate silently on a Claude Code format change. The repair
path is the override. A module that cannot load blocks through ``degraded_exit``.

NOT COVERED: Codex (it does not run these hooks), the server-side openers (they run
``gh`` as a subprocess), spellings the parser cannot resolve to ``gh`` (a program held
in a variable, an alias, a shell function, a script, a command piped to ``bash``, process
substitution, ``find -exec``, ``flock``, ``watch``, ``script -c``, ``ssh``, ``gh api``,
``hub``), a script earlier in the command that changes the branch, and environment or
config spellings of a repo beyond the plain ones (``source ./e.sh``, ``GIT_CONFIG_GLOBAL``).
These need a deliberate spelling, which the threat model excludes. With no stored default
and more than one remote, any remote naming the public repo puts a create in scope;
`gh repo set-default` or ``--repo`` settles it. A command the parser cannot read at all (over its length bound, a
subcommand built by expansion, ``eval``) is not judged here: the push guard's blind-spot
net refuses it, and a test pins that.

A REVIEW COUNTS FOR THE BRANCH, not for a commit: review then fix is the normal flow,
so later commits do not void it. A review of the branch's first commit therefore
still passes after fifty more. What the reviewer concluded is not read, except a ``genesis-architect`` run's closing
``Spec check:`` verdict and its ``Contradicts:`` lines (THE SPEC CHECK above). Nor is
what it was asked, beyond a spec file it names: a finished reviewer tied to the branch counts, even one asked a design
question, and a branch with no commits passes the same way. The tie is loose on purpose: a
record's ``gitBranch`` is the SESSION's branch when the reviewer started, not the reviewer's
own (equal in 940 of 943 reviewers), so a session on a branch ties any reviewer it runs.
A word-like branch or worktree name (`follow-up`) is tied by the word in a prompt.
"""

from __future__ import annotations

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
#: "Building from a spec"). Refused in a dispatched session; logged.
DEPARTURE_SIGIL = "departure-approved"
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
_WORD_BREAK = re.compile(r"[\s`'\"(),;<>\[\]{}=|*]+")
_RANGE = re.compile(r"\.{2,3}")
_REV_SUFFIX = re.compile(r"[~^]")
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


def _prompt_words(prompt: str) -> set[str]:
    """The prompt's words, a diff range split and sentence punctuation dropped."""
    words: set[str] = set()
    for raw in _WORD_BREAK.split(prompt):
        for part in _RANGE.split(raw):
            word = part.rstrip(".,:;!?@")
            if word:
                words.add(word)
    return words


def _branch_named(words: set[str], head: str, remotes: frozenset[str]) -> bool:
    """A whole word is the branch, or that branch under a real remote, ref prefix or owner.

    Compared whole, because a boundary pattern ties `feat/x` to `archive/feat/x`, and
    `release/1.2` to `release/1.2.1`.
    """
    for word in words:
        bare = _REV_SUFFIX.split(word, maxsplit=1)[0]
        left, _, right = bare.partition(":")
        for spelling in (bare, left, right):
            ref = spelling.removeprefix("refs/heads/").removeprefix("refs/remotes/")
            if ref == head:
                return True
            remote, _, rest = ref.partition("/")
            if rest == head and remote in remotes:
                return True
    return False


def _branch_is_distinctive(head: str) -> bool:
    """A branch called `fix` or `dev` is a word in nearly any prompt, not a tie."""
    return "/" in head or "-" in head


def _worktree_named(words: set[str], checkout: str, worktree: str) -> bool:
    """A path into this checkout, or its bare name when that name is not a plain word.

    Another directory of the same name is another worktree, and a directory called `review`
    is not named by "please review this" or by `src/review.py`.
    """
    for word in words:
        if "/" not in word:
            if "-" in worktree and word == worktree:
                return True
            continue
        path = os.path.expanduser(word).rstrip("/")
        if path.startswith("/"):
            if _is_inside(path, checkout):
                return True
            continue
        parts = path.removeprefix("./").split("/")
        if worktree in parts:
            upto = parts[: parts.index(worktree) + 1]
            if len(upto) == 1 and "-" in worktree:
                return True
            if len(upto) > 1 and checkout.endswith("/" + "/".join(upto)):
                return True
    return False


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
    1,183 reviewer transcripts).
    """
    if message is None:
        return False
    return message.get("stop_reason") == "end_turn" and message.get("model") != "<synthetic>"


def _is_inside(path: object, checkout: str) -> bool:
    return isinstance(path, str) and (path == checkout or path.startswith(f"{checkout}/"))


def _is_reviewer(agent_type: str, prompt: str) -> bool:
    if agent_type in _REVIEWER_TYPES:
        return True
    return agent_type == "general-purpose" and _CODE_REVIEW_RECIPE.match(prompt) is not None


def _tied(first: dict, prompt: str, head, checkout, worktree, remotes, base_branch) -> bool:
    """Whether a run whose first record is ``first`` is tied to ``head``."""
    words = _prompt_words(prompt)
    recorded = first.get("gitBranch")
    # A directory ties only a session that was on this branch or the default one: a
    # session on another feature branch may have reviewed that work here, before this
    # worktree moved on. Naming the branch or worktree in the prompt still ties it.
    held_then = recorded in (head, base_branch, "HEAD", None, "")
    return bool(
        recorded == head
        or (checkout and held_then and _is_inside(first.get("cwd"), checkout))
        or (_branch_is_distinctive(head) and _branch_named(words, head, remotes))
        or (checkout and worktree and _worktree_named(words, checkout, worktree))
    )


def has_reviewer_evidence(
    transcript_path: str,
    head: str,
    checkout: str | None,
    worktree: str | None,
    remotes: frozenset[str] = frozenset(),
    base_branch: str | None = None,
) -> bool:
    """Whether a reviewer of this session finished a run tied to ``head``.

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
            if not _tied(first, prompt, head, checkout, worktree, remotes, base_branch):
                continue
            message = _final_message(transcript)
            if message is not None:
                ended += 1
                keyed += "stop_reason" in message
            if _finished(message):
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
            if tied_only and not _tied(
                first, prompt, head, checkout, worktree, remotes, base_branch
            ):
                continue
            message = _final_message(transcript)
            if not _finished(message):
                continue
            words = _prompt_words(prompt)
            here = bool(
                (head and _branch_is_distinctive(head) and _branch_named(words, head, remotes))
                or (checkout and worktree and _worktree_named(words, checkout, worktree))
            )
            if here_only and not here:
                continue  # #5229: only reviews whose prompt names this branch or worktree
            runs.append((transcript.stat().st_mtime, prompt, _message_text(message), here))
        except (OSError, ValueError, AttributeError, TypeError):
            continue  # one unreadable record is not evidence either way (AM-32)
    verdicts: dict[str, tuple[str, list[str]]] = {}
    unreadable: set[str] = set()
    named = False
    malformed = False
    for _ended, prompt, text, here in sorted(runs, key=lambda run: run[0]):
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
        malformed = False  # AM-28: a newer valid verdict
        grade, name = verdict
        unreadable -= specs  # AM-24: a valid verdict answers every spec its prompt names
        if name is None:
            continue
        named = True
        unreadable.discard(name)
        if grade == "NOT GIVEN":
            continue
        replaces = here or newest_wins
        if grade == "CLEAN" and not replaces and verdicts.get(name, ("",))[0] == "CONTRADICTS":
            continue  # AM-23: a run that may have read another diff does not clear it
        lines = [ln.strip() for ln in text.splitlines() if _CONTRADICTS_LINE.match(ln.strip())]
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


def _targets_public_repo(
    guard, flags: _CreateFlags, cmd: str, cwd, canonical: str, *, retargeted: bool
) -> bool:
    if flags.repo is not None:
        return _repo_is_public(guard, flags.repo, canonical)
    if _SETS_GH_REPO.search(_QUOTED.sub("", cmd)) or _QUOTED_GH_REPO.search(cmd):
        raise _Unverifiable("GH_REPO is changed in the command")
    if os.environ.get("GH_REPO"):
        return _repo_is_public(guard, os.environ["GH_REPO"], canonical)
    if cwd is guard._CWD_UNKNOWN or cwd is None:
        raise _Unverifiable("the directory this command runs in could not be resolved")
    listing = _remotes(cwd)
    default = _stored_default(guard, listing, cwd)
    if default is not None and not retargeted:
        return any(_identity_is_public(i, canonical) for i in default)
    # By URL: a remote configured with none (say in global config) lists its name alone.
    urls = [w[1] for w in _fetch_rows(listing)]
    identities = [i for i in map(guard._repo_identity_from_url, urls) if i is not None]
    if any(_identity_is_public(i, canonical) for i in identities):
        return True
    # gh follows an ssh alias from ~/.ssh/config to github.com (measured), so a remote with
    # this repo's name on a host it does not recognise is unproven either way.
    if any(repo == canonical.casefold() for _, repo in identities):
        raise _Unverifiable("a remote has this repository's name on a host that may be an alias")
    if retargeted:  # read before the step ran, so "another repo" may no longer hold
        raise _Unverifiable("an earlier step may change which repository this is")
    return False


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
    """A `cd` after any other step may be conditional, or text in a heredoc body."""
    opening = True
    for earlier in segs:
        if earlier is seg:
            return False
        if earlier.exe != "cd":
            opening = False
        elif not opening:
            return True
    return False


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


def _linked_worktree_holding(cwd, head: str) -> str | None:
    """The linked worktree that has ``head`` checked out. The first entry is the main one."""
    listing = _git(cwd, "worktree", "list", "--porcelain") or ""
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
    listing = _git(cwd, "worktree", "list", "--porcelain") or ""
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


_UNREADABLE_BODY = (
    "BLOCKED: could not read the PR body: pass it with --body-file or a quoted heredoc. "
    "This session has a spec-named review, so the body's `Spec:` line must be readable."
)


def _no_verdict_refusal(named: str) -> str:
    return (
        f"BLOCKED: the PR body says `Spec: {named}`, and no finished `genesis-architect` "
        "review of this branch ends on a `Spec check:` verdict for it. Run "
        "`genesis-architect` with the spec named, then retry."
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
    state: SpecState, body: str | None, here: SpecState | None = None
) -> SpecVerdict | None:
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
            return SpecVerdict(held.refusal + _HERE_ONLY_CLEARS, [])
    unread = state.unreadable
    if named:  # #5229: a create owes the specs its body names, not every spec
        unread = frozenset(n for n in unread if any(_of_spec(n, x) for x in named))
    if unread:
        names = ", ".join(sorted(unread))
        return SpecVerdict(
            "BLOCKED: could not verify the spec check: re-run `genesis-architect` with the "
            f"spec named ({names}). Its last line must be the `Spec check:` verdict.",
            [],
        )
    if state.malformed:
        return SpecVerdict(
            "BLOCKED: could not verify the spec check: a finished `genesis-architect` review's "
            "message mentions `Spec check:` but does not end on a valid verdict. Re-run "
            "it so it ends on the verdict line.",
            [],
        )
    if body is None:
        if state.spec_named:
            return SpecVerdict(_UNREADABLE_BODY, [])
        return None
    if named:
        lines, contradicted = [], False
        for x in named:
            if state.verdicts.get(x, ("",))[0] not in ("CLEAN", "CONTRADICTS"):
                return SpecVerdict(_no_verdict_refusal(x), [])
        for name, (grade, found) in state.verdicts.items():
            # AM-3: every reviewed name in a named spec's family is owed, as D3 owes
            # its could-not-verify names.
            if grade == "CONTRADICTS" and any(_of_spec(name, x) for x in named):
                contradicted = True
                lines += [ln for ln in found if ln not in lines]
        lines += [ln for ln in (held.contradicts if held else []) if ln not in lines]
        return SpecVerdict(None, lines) if contradicted or held else None
    lines = [
        ln for grade, found in state.verdicts.values() if grade == "CONTRADICTS" for ln in found
    ]
    lines += [ln for ln in (held.contradicts if held else []) if ln not in lines]
    contradicted = any(grade == "CONTRADICTS" for grade, _found in state.verdicts.values())
    return SpecVerdict(None, lines) if contradicted or held else None


def _departure_refusal(head: str, lines: list[str]) -> str:
    listed = "\n".join(lines) if lines else "(the run graded a contradiction material)"
    return (
        f"BLOCKED: the spec-named review of '{head}' ends `Spec check: CONTRADICTS`, so its PR "
        f"does not open without the owner's yes. The material lines:\n{listed}\n"
        'Ask the owner about each line as build-session\'s "Building from a spec" says, record '
        "each answer, and run `genesis-architect` again with the spec named and this branch's "
        "name or worktree path in its prompt (only such a run clears it). Or, when the owner "
        f"has answered the question prompt with a yes, append `# {DEPARTURE_SIGIL}` to the "
        "create command (logged). A dispatched session cannot use it."
    )


def _unverified_refusal(head: str, lines: list[str]) -> str:
    return (
        f"BLOCKED: could not verify the spec check for '{head}': the session's review records "
        "could not be read within the hook's time budget. `# pr-review-waived` alone does not "
        "clear this. Retry; or, on the owner's yes to a question prompt, append "
        f"`# {SIGIL} {DEPARTURE_SIGIL}` (both: no review could be verified either; logged). A "
        "dispatched session cannot use it."
    )


def _refusal(head: str, reason: str | None) -> str:
    if reason:
        first = f"BLOCKED: could not verify a review of '{head}' before opening its PR: {reason}"
    else:
        first = (
            f"BLOCKED: no independent review of '{head}' found in this session, so its PR does "
            "not open.\nRun /deep-review, or a code-reviewer agent or /code-review from this "
            "branch's checkout, wait for it to finish, then retry. A reviewer started from "
            "elsewhere, or while this session was on another feature branch, must name this "
            "branch or worktree in its prompt. A self-review does not count. If this command only writes text that mentions a create, use the Write tool: "
            "a heredoc body reads as commands here."
        )
    return (
        f"{first}\n"
        f"If the owner approves opening it unreviewed, ask in chat; on their yes append "
        f"`# {SIGIL}` to the create command (logged). A dispatched session cannot use it."
    )


def _judge(
    guard, segs: list, seg, cmd: str, payload: dict, canonical: str
) -> tuple[bool, str, str | None, SpecVerdict | None]:
    """``(needs a yes, head to name, why it could not be verified, what the spec owes)``."""
    flags = _create_flags(seg.argv, has_heredoc="<<" in seg.raw)
    head = (flags.head or "").rsplit(":", 1)[-1] or "this branch"
    try:
        if flags.unknown:  # it may have taken the next word, so nothing read after it holds
            raise _Unverifiable("the command has a word or option this check does not know")
        cwd = guard._effective_cwd(cmd, payload, seg)
        _time_left()
        untracked = _directory_untracked(guard, segs, seg)
        if flags.repo is None and untracked:
            raise _Unverifiable("a step changes directory in a way this cannot follow")
        retargeted = _retargeted_before(segs, seg)
        if not _targets_public_repo(guard, flags, cmd, cwd, canonical, retargeted=retargeted):
            named = flags.repo is not None or os.environ.get("GH_REPO")
            if not named and _cd_may_not_have_run(segs, seg):
                raise _Unverifiable("a `cd` after another step may not have run; use --repo")
            return False, head, None, None
        if flags.head is None and (untracked or _moved_before(segs, seg)):
            raise _Unverifiable("an earlier step may change the branch; name it with --head")
        if sum(s.raw == seg.raw for s in segs) > 1:  # `_effective_cwd` stops at the first
            raise _Unverifiable("the same create appears twice; run them separately")
        if cwd is guard._CWD_UNKNOWN or cwd is None:
            raise _Unverifiable("the directory this command runs in could not be resolved")
        head, tied_dir, worktree = _branch_context(flags, cwd)
        transcript = payload.get("transcript_path") if isinstance(payload, dict) else None
        remotes = frozenset((_git(cwd, "remote") or "").split())
        base = _default_branch(cwd)
        reviewed = has_reviewer_evidence(
            str(transcript or ""), head, tied_dir, worktree, remotes, base
        )
        # Read whether or not a review was found: a waived create still owes its spec.
        state = spec_check_state(str(transcript or ""), head, tied_dir, worktree, remotes, base)
        _time_left()
        here = spec_check_state(
            str(transcript or ""), head, tied_dir, worktree, remotes, base, here_only=True
        )
        spec = _spec_verdict(state, _create_body(cmd, segs, seg, cwd), here)
    except _BudgetSpent as exc:
        return True, head, f"{exc}.\n{exc.remedy}", SpecVerdict(None, [], True)  # AM-25
    except _Unverifiable as exc:
        transcript = payload.get("transcript_path") if isinstance(payload, dict) else None
        return (
            True,
            head,
            f"{exc}.\n{exc.remedy}",
            _spec_fallback(
                str(transcript or ""), _body_best_effort(guard, segs, seg, cmd, payload)
            ),
        )
    return not reviewed, head, None, spec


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
        return True, "this branch", f"{exc}.\n{exc.remedy}", SpecVerdict(None, [], True)


def _on_budget_alarm(_signum, _frame):
    """W3: a read blocked past the budget ends as "could not verify". It stops an
    interruptible block (a FIFO, a FUSE mount); an uninterruptible (D-state) read is not."""
    raise _BudgetSpent("the check ran past the hook's time budget")


def main() -> int:
    global _deadline
    _deadline = time.monotonic() + _BUDGET_S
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
    for seg, needed, head, reason, spec in judged:
        if spec is not None and spec.refusal:
            return _refuse(spec.refusal)  # no sigil clears it
        if (
            spec is not None
            and spec.unverified
            and not has_trailing_override(seg.raw, DEPARTURE_SIGIL)
        ):
            return _refuse(_unverified_refusal(head, spec.contradicts))  # AM-25, before the waiver
        if needed:
            if not has_trailing_override(seg.raw, SIGIL):
                return _refuse(_refusal(head, reason))
            if guard._is_dispatched():
                return _refuse(
                    f"BLOCKED: `# {SIGIL}` records the owner's yes in chat, and a dispatched "
                    "session has nobody present to give it. Run a reviewer agent instead."
                )
            waived.append((head, _head_sha(guard, cmd, payload, seg)))
        if spec is not None:  # CONTRADICTS, or unverified: the owner's yes, or another review
            if not has_trailing_override(seg.raw, DEPARTURE_SIGIL):
                return _refuse(_departure_refusal(head, spec.contradicts))
            if guard._is_dispatched():
                return _refuse(
                    f"BLOCKED: `# {DEPARTURE_SIGIL}` records the owner's answer to a question "
                    "prompt, and a dispatched session has nobody present to give it."
                )
            departed.append((head, _head_sha(guard, cmd, payload, seg), spec.unverified))
    # Logged only now: a later create in the same command can still refuse the whole of it.
    for _head, sha in waived:
        guard._note_override(SIGIL, waived="pr-open-review", head=sha)
    for _head, sha, unverified in departed:
        label = "spec-unverified" if unverified else "spec-departure"  # AM-27
        guard._note_override(DEPARTURE_SIGIL, waived=label, head=sha)
    if waived or departed:
        guard._flush_overrides("allowed")
    notes = []
    if waived:
        names = ", ".join(f"'{head}'" for head, _sha in waived)
        notes.append(f"NOTE: opening {names} unreviewed on the owner's yes (logged).")
    if departed:
        names = ", ".join(f"'{head}'" for head, _sha, _unverified in departed)
        notes.append(f"NOTE: opening {names} with a spec departure the owner approved (logged).")
    if notes:
        _tell_session("\n".join(notes))  # one JSON object: the harness reads one
    return 0


if __name__ == "__main__":
    run_guard(main, "pr_open_review_gate")
