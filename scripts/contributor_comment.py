#!/usr/bin/env python3
"""Post a maintainer comment on an outside contributor's PR, after checking it.

    contributor_comment.py post --pr N --head SHA --body-file F [--dry-run]

Every free-text comment addressed to a contributor on a PR's timeline (a design
verdict, a rework spec, a status note) goes through this script; a bare
``@codex review`` request and in-thread replies to review findings do not
(closing-session skill, "Outside contributors' PRs").

Why it exists: an audit of comments posted on outside contributors' PRs found
most agent drafts needed factual fixes, many posted comments needed public
corrections, and the PR head often moved between the review and the post. The
checks lived only in one session's scratch script, whose rebase check printed
SKIP and posted anyway. Here a refusal returns before anything is posted.

Refusal rules (all reported together, nothing posted):
  R1  a mention of a review bot (``@codex``, ``@coderabbit``, ``@coderabbitai``):
      it starts a review run nobody asked for.
  R2  advice to rewrite history (rebase, force-push, squash, amend). A pushed
      branch takes main merged IN; these verbs pass only when a negation governs
      them in the same clause ("no need to rebase") or a determiner makes them a
      noun ("the rebase carried over"). Fails closed: a false refusal is
      reworded, never posted.
  R3  an owner-only sigil, read from ``scripts/hooks/git_push_guard.py`` (one
      closed list, never copied). If that list cannot be loaded, the comment is
      refused.
  R4  attributing a decision to "the owner": contributor text says "the
      maintainers".

Then the PR is read live: it must be OPEN with a head starting with ``--head``
(7 to 40 hex characters). If the body does not name that head, a last line
``Reviewed at head `<sha7>`.`` is appended. The post itself is
``file_tracker_issue.py --comment-on``: tracker resolution to the fork-network
root, write permission, the privacy scan, the duplicate check and the
INDETERMINATE reconciliation all come from there, and its exit code is returned.

Residual: the head check and the post are separate calls seconds apart; GitHub
has no conditional comment.

Exit codes: 0 posted (or dry run OK) · 2 refused, nothing posted · 3 identical
comment already exists · 4 INDETERMINATE, read the PR before retrying · 1
unexpected error.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import file_tracker_issue as filer  # noqa: E402 - path set above

_BOT_MENTION = re.compile(r"(?<![\w@])@(codex|coderabbitai|coderabbit)\b", re.IGNORECASE)

_REWRITE_FORMS = (
    r"--force-with-lease",
    r"\bpush\b(?:(?!\bpush\b)[^\n;])*?\s(?:--force\b|-f\b|\+\S)",
    r"\bforce[- ]?push\w*",
    r"\bre-?bas\w*",
    r"\bsquash(?![- ]merg)\w*",
    r"\bamend(?!ments?\b)\w*",
)
_REWRITE_VERB = re.compile("|".join(_REWRITE_FORMS), re.IGNORECASE)
# Each form is searched on its own, so a push command's span never hides another
# verb inside it ("don't push yet (rebase first and then git push --force)"); the
# push form stops at another `push`, so a negated first push cannot swallow a
# second, forced one.
_REWRITE_PARTS = tuple(re.compile(f, re.IGNORECASE) for f in _REWRITE_FORMS)
# A negation counts only when it ends within two words of the verb and only glue
# words sit between ("don't forget to rebase" and "not hard to rebase" do not count).
_NEGATION = re.compile(
    r"\b(?:don['’]?t|do not|never|no need to|not|instead of|rather than|avoid|without"
    r"|shouldn['’]t|can['’]t|cannot|won['’]t|doesn['’]t|isn['’]t)\b",
    re.IGNORECASE,
)
# The only words that may sit between a negation and the verb it governs
# ("don't ever rebase", "no need to rebase", "don't rebase or force-push").
_NEGATION_GLUE = frozenset(
    {"to", "ever", "need", "needs", "have", "want", "you", "bother", "try", "or", "and"}
)
# A clause ends at , ; ! ? — or a newline, and at . or : followed by space or end
# (so "file.py" and "12:30" do not split a clause).
_CLAUSE_BREAK = re.compile(r"[,;!?—\n]|[.:](?=\s|$)|\s[-–]\s|\bbut\b", re.IGNORECASE)
# The other dashes read as a hyphen ("force-push" typed with a non-breaking hyphen).
_HYPHENS = str.maketrans({"‐": "-", "‑": "-", "‒": "-", "–": "-"})
# "the rebase carried over" is a noun; "needs a rebase" and "your rebase" are advice.
_DETERMINERS = frozenset({"the", "this", "that", "their", "his", "her"})

_OWNER = re.compile(r"\b(?:the|project) owner(?:['’]s)?\b", re.IGNORECASE)
_OWNER_THING = re.compile(r"\bowner['’]s (?:call|decision|ruling)\b", re.IGNORECASE)
_DECISION_VERBS = frozenset(
    {
        "decided",
        "decide",
        "decides",
        "ruled",
        "approved",
        "wants",
        "asked",
        "said",
        "prefers",
        "chose",
        "leans",
        "rejected",
        "rejects",
        "declined",
        "declines",
        "refused",
        "vetoed",
        "reject",
        "decline",
        "refuse",
        "refuses",
        "veto",
        "vetoes",
    }
)
_WORD = re.compile(r"[A-Za-z'’]+")

_HEAD = re.compile(r"[0-9a-fA-F]{7,40}")


def _owner_only_sigils() -> tuple[str, ...]:
    """The closed list of owner-only sigils, from the push guard itself."""
    hooks = str(_SCRIPTS / "hooks")
    if hooks not in sys.path:
        sys.path.insert(0, hooks)
    import git_push_guard  # noqa: PLC0415 - loaded only when a body is checked

    return tuple(git_push_guard._OWNER_ONLY_MERGE_SIGILS) + tuple(
        git_push_guard._OWNER_ONLY_PR_OPEN_SIGILS
    )


def _clauses(text: str) -> list[str]:
    return _CLAUSE_BREAK.split(text.translate(_HYPHENS))


def _negated(before: str) -> bool:
    """A negation ending within two words of the verb governs it, unless it asks
    "why": "why not rebase?" and "why don't you squash?" are advice."""
    for m in _NEGATION.finditer(before):
        prior = _WORD.findall(before[: m.start()])
        if prior and prior[-1].lower() == "why":
            continue
        after = _WORD.findall(before[m.end() :])
        if len(after) <= 2 and all(
            w.lower() in _NEGATION_GLUE or _REWRITE_VERB.fullmatch(w) for w in after
        ):
            return True
    return False


def _operation(matched: str) -> str:
    """The fixed name of a matched rewrite verb: the draft's own text never reaches a
    refusal, since a matched push command can carry a credential-bearing remote URL."""
    m = matched.lower()
    if "push" in m or "force" in m:
        return "force-push"
    if "bas" in m:
        return "rebase"
    if m.startswith("squash"):
        return "squash"
    return "amend"


def _rewrite_advice(body: str) -> list[str]:
    """The operations a body advises, by fixed name only."""
    found: list[str] = []
    for clause in _clauses(body):
        for m in (m for part in _REWRITE_PARTS for m in part.finditer(clause)):
            before = clause[: m.start()]
            if _negated(before):
                continue
            words = _WORD.findall(before)
            if words and words[-1].lower() in _DETERMINERS:
                continue
            found.append(_operation(m.group(0)))
    return found


def _owner_attribution(body: str) -> list[str]:
    found = [m.group(0) for m in _OWNER_THING.finditer(body)]
    for clause in _clauses(body):
        for m in _OWNER.finditer(clause):
            near = _WORD.findall(clause[: m.start()])[-3:] + _WORD.findall(clause[m.end() :])[:4]
            if any(w.lower() in _DECISION_VERBS for w in near):
                found.append(m.group(0))
    return found


def refusals(body: str) -> list[str]:
    """Every rule the body breaks, as messages; empty means it may be posted."""
    out: list[str] = []
    bots = sorted({m.group(0).lower() for m in _BOT_MENTION.finditer(body)})
    if bots:
        out.append(
            f"R1 mentions {', '.join(bots)}: a bot mention starts a review run. "
            "Remove it; request a review in its own comment when one is wanted."
        )
    rewrites = _rewrite_advice(body)
    if rewrites:
        out.append(
            f"R2 advises rewriting history ({', '.join(sorted(set(rewrites)))}): a pushed "
            'branch takes main merged in. Reword ("merge main into your branch"), or put '
            "the negation in the same clause."
        )
    try:
        sigils = _owner_only_sigils()
    except Exception as exc:  # noqa: BLE001 - any load failure refuses
        out.append(
            f"R3 could not load the owner-only sigil list ({type(exc).__name__}); run from "
            "a fresh origin/main worktree."
        )
    else:
        named = [
            s
            for s in sigils
            if re.search(rf"(?<![\w-]){re.escape(s)}(?![\w-])", body, re.IGNORECASE)
        ]
        if named:
            out.append(
                f"R3 names owner-only sigil(s) {', '.join(named)}: contributor text never "
                "carries one. Describe the decision in words instead."
            )
    owners = _owner_attribution(body)
    if owners:
        out.append(
            'R4 attributes a decision to the owner: say "the maintainers" in contributor text.'
        )
    return out


def _stamped(body: str, head: str) -> str:
    sha7 = head[:7].lower()
    if sha7 in body.lower():
        return body
    return body.rstrip("\n") + f"\n\nReviewed at head `{sha7}`.\n"


def _post(args, run: filer.Runner) -> int:
    try:
        body = Path(args.body_file).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(
            f"REFUSED: cannot read the body file ({type(exc).__name__}). Nothing posted.",
            file=sys.stderr,
        )
        return filer._finish(2)
    if not body.strip():
        print("REFUSED: the body is empty. Nothing posted.", file=sys.stderr)
        return filer._finish(2)
    if not _HEAD.fullmatch(args.head):
        print("REFUSED: --head must be 7 to 40 hex characters. Nothing posted.", file=sys.stderr)
        return filer._finish(2)
    problems = refusals(body)
    if problems:
        for p in problems:
            print(f"REFUSED {p}", file=sys.stderr)
        print("Nothing posted.", file=sys.stderr)
        return filer._finish(2)
    try:
        slug = filer.resolve_tracker(run)
        pr = filer._gh_json(
            run, ["gh", "pr", "view", str(args.pr), "--repo", slug, "--json", "state,headRefOid"]
        )
    except filer.Refused as exc:
        print(f"REFUSED: {exc}. Nothing posted.", file=sys.stderr)
        return filer._finish(2)
    except (OSError, subprocess.SubprocessError) as exc:
        print(
            f"REFUSED: could not read the PR ({type(exc).__name__}). Nothing posted.",
            file=sys.stderr,
        )
        return filer._finish(2)
    live = str(pr.get("headRefOid") or "")
    if pr.get("state") != "OPEN":
        print(
            f"REFUSED: PR #{args.pr} is {pr.get('state')}, not OPEN. Nothing posted.",
            file=sys.stderr,
        )
        return filer._finish(2)
    if not live.lower().startswith(args.head.lower()):
        print(
            f"REFUSED: PR #{args.pr} head is now {live[:12]}, not {args.head}. Review the new "
            "head before commenting. Nothing posted.",
            file=sys.stderr,
        )
        return filer._finish(2)
    text = _stamped(body, live)
    fd, tmp = tempfile.mkstemp(prefix="contributor-comment-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        argv = ["--comment-on", str(args.pr), "--body-file", tmp]
        code = filer.main(argv + (["--dry-run"] if args.dry_run else []), run=run)
        if args.dry_run and code == 0:
            print(filer._redact_home(f"would post to {slug}#{args.pr} at {live[:7]}:\n\n{text}"))
        return code
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def main(argv: Sequence[str] | None = None, run: filer.Runner = filer._run) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    post = sub.add_parser("post", help="check a comment, then post it")
    post.add_argument("--pr", type=int, required=True)
    post.add_argument("--head", required=True, help="the head SHA you reviewed (7-40 hex)")
    post.add_argument("--body-file", required=True)
    post.add_argument("--dry-run", action="store_true", help="run every check, post nothing")
    args = ap.parse_args(argv)
    if args.pr <= 0:
        ap.error("--pr must be a positive number")
    return _post(args, run)


if __name__ == "__main__":
    sys.exit(main())
