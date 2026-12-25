#!/usr/bin/env python3
"""A foreground `gh issue create` carries the answers the premise gate reads, before it posts.

WHY. The premise gate Action (``scripts/premise_gate.py``) labels an issue
``premises-missing`` only after it is public. MEASURED 2026-11-02 (``gh issue list
--state all --search "created:>=2026-10-28"``, 84 rows, a short read): 56 of 84
carried that label. Publication cannot be undone, and the fix is one edit to the
body, so this hook asks for it at the one moment it is cheap.

PreToolUse: Bash. It BLOCKS (stderr + exit 2) a foreground ``gh issue create`` (or
its alias ``new``) when the server gate's own rule, ``premise_gate.owed_answers``,
says the body owes answers: the ``## Premise checks`` answers for a work issue (the
six, or the nine-item form's Problem block; ``premise_gate.premise_gaps``),
the five ``## Verification`` answers for one labelled ``bug`` and created before
``FORM_EPOCH`` (the hook stamps the current time, so from the epoch a ``bug``
create owes the Problem block too). The block names the
missing section and numbers, shows the format, and points at ``python3
scripts/premise_gate.py check <number>``. It also BLOCKS a body with no summary
ahead of its first section heading, ``premise_gate.summary_short``: fewer than
``SUMMARY_MIN_CHARS`` characters of rendered prose before its first ``## What
happens``, ``## Expected``, ``## Premise checks`` or ``## Verification`` heading
(owner, 2026-11-20: an issue opens with a plain-words summary; 2026-12-02: the
summary stands alone). A bug-form body is exempt and an unparseable one
passes, as on the server, which labels the same bodies ``summary-missing``. In
the same way it BLOCKS a body without its narrative sections,
``premise_gate.sections_short``: a ``## What happens`` and a ``## Expected``
heading, each with prose under it (owner, 2026-12-01: the documented shape is
enforced, not recommended); the server labels those ``sections-missing``. And
it BLOCKS a create whose ``-l`` labels miss a required axis: exactly one
``kind:``, ``area:``, ``source:`` and ``priority:`` label from
``config/issue_labels.yaml`` (``issue_labels.gaps``; ``bug`` or a bug-form body
supplies ``kind:defect``). The labels need no body, so they are judged even when
the body is not read; the server labels the rest ``labels-missing``. And it
BLOCKS a readable body without a valid ``## Evidence`` section after ``## Expected``
(``issue_evidence.problems``; spec R-40 to R-43, owner 2026-11-20 and 2026-12-08):
``Seen in operation:`` says where the problem happened, or ``no`` with exactly one of
``Reachable because:``, ``Exempt: owner`` or ``Exempt: security``; a defect
(``kind:defect`` or ``bug``, or a Verification section) adds a ``Cause:`` line,
``confirmed: <evidence>`` or ``suspected, <NN>%: <falsifier>``. A bare ``no`` is a
finding below the filing bar, and the block prints the ``follow_up_create`` call
that tables it under a ``dedup_key``. The lines are checked for form, never truth.
Only this hook and ``file_tracker_issue.py`` apply it: the server cannot tell an
agent filing from the owner or a contributor, whom the bar exempts, so there is no
server label behind it. It asks for work, never for approval, so the agent can
satisfy it alone.

IT ALSO NOTES, NEVER BLOCKS, A LIKELY GATE ISSUE FILED ELSEWHERE (owner, 2026-12-16).
Review-gate work is maintainers-only, always, and ``area:gates``
(``premise_gate.MAINTAINER_AREAS``) is how every filing path recognises it. When a
create's title or body names a file on the enforcement-hook surface
(``review_budget.HOOK_SURFACE_PREFIXES``/``HOOK_SURFACE_FILES``) and its labels carry
no such area, an agent-facing NOTE (``additionalContext`` on the allow path, appended
to a block's text otherwise) says to file it under ``area:gates`` if it is gate work.
That surface is wider than the review gates, so the session decides; the exit code
never changes for it, and anything it cannot read says nothing. The check is
``issue_gates_note.gates_note``, which ``scripts/file_tracker_issue.py`` prints too, so a
filing through that script, which this hook never sees, gets the same note.

A DISPATCHED SESSION IS NEVER BLOCKED. ``GENESIS_CC_SESSION=1`` (the stamp
``needs_user.is_dispatched`` reads) exits 0 before anything else runs, a broken
hook tree included. Supervised relay conversations carry the same stamp and pass
too: a coverage choice, made by the owner's foreground-only ruling.

IT BLOCKS ONLY WHAT IT CAN READ IN FULL. Everything it is unsure of passes in
silence, and the server label stays the backstop. A create is judged only when all
of these hold:

* the parse is clean (no blind spot), the segment's verb resolved, and the argv
  carries no flag the gh table does not model and no positional;
* no heredoc the parser did not excise opens before it. ``excise_data_heredoc``
  removes one proven data heredoc; any other heredoc's body lines come back as
  segments, so a line reading ``gh issue create …`` inside a file being written
  would otherwise be judged as a command (MEASURED: ``cat > f <<'EOF'``, ``gh -R
  o/r issue create -F - <<'EOF'`` and ``python3 - <<'EOF'`` bodies all do);
* it files something: not ``--help``, ``--template`` or ``--recover``, and
  ``--web``/``--editor`` read FALSE by their last value in pflag's boolean set (a
  value outside it, ``--web=yes``, is unknown; gh refuses it). gh files nothing for
  those without a terminal, nor for a create with no ``-t``/``--title``, so it must
  carry a title and a body flag;
* its target is the configured public repo (``github.user``/``github.public_repo``
  in ``~/.genesis/config/genesis.yaml``; none configured enforces nothing): an
  explicit ``-R``/``--repo``, or with none, the payload cwd's git remotes, read
  locally: the ``gh repo set-default`` choice (only the value ``base``; an
  ``OWNER/REPO`` value is unknown), else EVERY remote must name it.
  ``GH_HOST`` anywhere, and for an implicit target ``GH_REPO`` or an in-command
  ``GIT_*=``/``GH_*=`` assignment, an earlier ``cd``/``pushd``/``popd`` or ``git
  remote``/``git config``/``gh repo`` step, or a wrapper before ``gh`` each make
  the target unknown; an earlier function or alias definition makes ``gh`` itself
  unknown;
* the body is known, by the rules in ``pr_body_reader``, a module other gates
  can share: ``--body-file`` beats ``--body`` and the last of each wins (as
  gh reads them). A file is read only if it is regular, at most 256 KB (a bound on
  the READ; GitHub's own body limit fits) and UTF-8, the raw command has no
  ``<(``/``>(``, and either the create is the command's FIRST step or every earlier
  step is proven unable to write it. An earlier step may write a file without
  looking like a writer (``rg --pre``, a process substitution), so the proof is a
  CLOSED allow-list (``_INERT``): every earlier segment runs ``cd``, ``echo``,
  ``grep``, ``true``, ``test`` or ``[`` as its first raw word (no ``NAME=value``
  before it, no wrapper such as ``env`` or ``command``, a substitution's own
  segment counted too), no grep word starts ``--pre``, and the raw command
  contains no ``tee`` and no ``>`` character, quoted or not, except in a token
  (delimited by whitespace, ``;``, ``&&`` or ``||``) that is exactly ``2>&1`` or
  ``2>/dev/null``. One more earlier step is trusted: the push guard's own
  first-push step,
  ``git push [-u|--set-upstream|-q|--quiet|-v|--verbose|--no-verify] [origin [refspec]]``
  as the command's first step, joined by ``&&`` straight to the create, with
  nothing after the create (#5215;
  ``pr_body_reader._trusted_push`` names its residuals). A relative
  path behind a ``cd`` stays unknown (the cwd is). ``-F -`` and
  the ``"$(cat <<'EOF'`` idiom (matched whole, so a concatenated tail is never
  dropped) are read from the heredoc the parser excised. A ``--body`` value with any
  ``$`` or backtick, or with a substitution step, is unknown: the argv is past quote
  removal, so a single-quoted literal cannot be told from an expansion;
* every ``-l``/``--label`` value is literal and holds no quote or line break
  (``_UNREAD_LABEL_CHARS``: gh reads the value as one CSV record with Go's reader,
  which agrees with a plain comma split only then), and is read as gh resolves it:
  a name equal to ``bug`` in any case counts as ``bug`` (gh matches label names
  case-insensitively, so ``-l Bug`` files the repo's ``bug``);
* ``markdown-it`` is importable, so the answers are read as the server reads them;
* the answers are read within ``_PARSE_LIMIT_S``. markdown-it is super-linear on
  hostile input and no size cap keeps it inside the hook's budget, so the read has
  its own clock and parses each text once. Past the limit the create passes and the
  hook SAYS it did not check (``additionalContext``, the channel an exit 0 delivers).

FAIL DIRECTIONS. A broken ``hook_input`` refuses locally (exit 2, ``GUARD
DEGRADED``), like ``full_suite_guard``: nothing it could import can recover it.
The parser and the gate are imported LAZILY, after a cheap raw-text prefilter, so
a command that names no issue create never pays for them; when that import fails,
``hook_input.degraded_exit`` blocks a command whose raw text names ``issue
create``/``issue new`` and allows the rest with a notice. Any error while judging
exits 0 in silence. An unreadable ``config/issue_labels.yaml`` blocks nothing:
the label check is skipped with an ``additionalContext`` note, and the premise
rules above still run.

The hook runs the main checkout's copy (the ``genesis-hook`` launcher), the Action
the default branch's; between a merge and a local pull the two can disagree. The
parity test proves agreement at one commit.

NOT COVERED: ``gh issue edit`` and ``gh api`` filings, creates in a dispatched
session, and every shape above that passes unread (a ``-l`` value with ``$`` or a
backtick included). The after-call read-back in ``issue_dup_advisory`` reports
an Evidence section missing from those, and the server's ``labels-missing`` covers
their labels. MEASURED 2026-12-08 over 644 ``gh issue create`` calls in 14 days of
this install's sessions: 561 passed the body as a file (read here), 17 inline with
no backtick (read), 28 inline with a backtick and 20 as a heredoc (unread unless the
parser excises the heredoc), 18 other spellings.

KNOWN RESIDUALS (round-1 class audit; each is rare, and most err toward passing):

* a quoted tilde (``-F "~/x"``) is expanded here, while gh opens the literal path
  and fails, so this blocks a create gh would refuse anyway;
* a LATER step that runs concurrently (a pipeline sibling, a ``&`` job) or the
  create's own ``> f`` can change the file after this read;
* an unquoted glob in a ``-b`` word: the argv is past expansion;
* short ``=value`` booleans (``-e=false``, ``-w=false``) are tokens the gh table
  does not model, so the create passes unread;
* ``GH_HOST``/``GH_REPO`` set only in the Bash tool's shell, not this hook's
  environment, are not seen; nor is a function or alias that shell defines for an
  allow-listed name (``grep``), which the in-command redefinition check cannot see;
* ``--attach`` appends to the body gh sends; ``prefer_editor_prompt`` makes gh
  refuse every create without a terminal; a ``url.<x>.insteadOf`` rewrite changes
  the remote gh sees but not the ``remote.*.url`` read here;
* label whitespace: ``-l ' bug'`` is stripped here, while gh looks up the name as
  typed and fails.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

#: Stamped on every Genesis-dispatched session (``needs_user._DISPATCH_ENV``; a test
#: pins the two equal). Read with ``os`` alone, before any sibling import, so a
#: dispatched session passes even when the hook tree is broken.
_DISPATCH_ENV = "GENESIS_CC_SESSION"


def _dispatched() -> bool:
    return os.environ.get(_DISPATCH_ENV) == "1"


if __name__ == "__main__" and _dispatched():
    sys.exit(0)

_HOOKS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HOOKS)
try:
    from hook_input import degraded_exit, field, read_payload  # noqa: E402
except Exception:  # noqa: BLE001 — nothing it could import can recover it
    if __name__ != "__main__":
        raise
    try:
        sys.stderr.write(
            "GUARD DEGRADED (issue_premise_gate): shared hook_input is incompatible; "
            "BLOCKING until the hook tree is repaired.\n"
        )
        sys.stderr.flush()
    except BaseException:  # noqa: BLE001 — diagnostics cannot change fail direction.
        pass
    os._exit(2)

#: The cheap prefilter: all three words, anywhere. Broad on purpose (`gh issue -R
#: o/r create` puts a flag between them); a hit only buys the parse.
_PREFILTER = (
    re.compile(r"(?<![\w-])gh(?![\w-])"),
    re.compile(r"\bissue\b"),
    re.compile(r"\b(?:create|new)\b"),
)
#: What a broken parser blocks: the narrow spelling, so the repair path survives.
_DEGRADED_GATED = r"\bissue\s+(?:create|new)\b"
#: A heredoc opener (`<<`, `<<-`), never a here-string (`<<<`).
_HEREDOC_OPENER = re.compile(r"(?<!<)<<(?!<)")
#: The parse's own clock, in seconds. The hook is registered with a 10 s timeout
#: (.claude/settings.json), and a killed hook lets the create through with no word.
#: MEASURED 2026-11-03 on 65,536-byte bodies, before the single-parse change (four
#: parses each): `*a ` x N 9.7 s, `[` x N 7.5 s, `- a` lines 5.0 s, `1. x` lists
#: 2.4 s; at 256 KB four shapes passed 20 s. No size cap fits, so the parse stops at
#: 4 s, leaving room for interpreter start, imports and the 3 s ``git config`` bound.
#: One budget for the whole command, not one per create.
_PARSE_LIMIT_S = 4.0
#: `git config` normally answers in milliseconds; an ``include.path`` naming a FIFO
#: blocks it forever (MEASURED in review). 3 s bounds that well inside the hook's 10 s
#: registration timeout, so a hung read costs 3 s and passes, not the full 10 s.
_GIT_CONFIG_TIMEOUT_S = 3
#: Steps that can make `gh` mean something else later in the same command.
_REDEFINERS = frozenset({"alias", "unalias", "function", "hash", "enable"})
#: An in-command assignment that can move gh's target (GIT_DIR, GH_REPO, GH_HOST, …).
_TARGET_ASSIGNMENT = re.compile(r"\b(?:GIT|GH)_\w*=")
_WEB = frozenset({"--web", "-w"})
_EDITOR = frozenset({"--editor", "-e"})
#: String flags gh refuses here, in any spelling: ``--template`` beside a body, and
#: ``--recover`` without a terminal (MEASURED, gh 2.100).
_NO_FILING = frozenset({"--template", "-T", "--recover"})
_TITLE = frozenset({"-t", "--title"})
#: A ``-l`` value holding any of these passes the create unread. gh splits the value
#: with pflag's ``readAsCSV``: Go's CSV reader, ONE record (spf13/pflag
#: string_slice.go), which also rejects a stray quote. Without a quote or a line
#: break, that record is exactly the value split on commas, the split read here; with
#: one, the two parsers can disagree. `$` and a backtick are expansions the argv no
#: longer shows.
_UNREAD_LABEL_CHARS = ('"', "\n", "\r", "$", "`")
_OPTIONS = (
    frozenset({"-R", "--repo", "-l", "--label", "-b", "--body", "-F", "--body-file"})
    | _WEB
    | _EDITOR
    | _NO_FILING
    | _TITLE
)

sp = pg = plan_doc = discarded_write = pr_body_reader = issue_labels = issue_evidence = None  # bound by _load()
#: Parse seconds spent so far, and the creates the clock stopped (reset per call).
_parse_spent = 0.0
_unchecked: list[str] = []
#: Agent-facing notes that never block (reset per call): the area:gates advisory.
_advisories: list[str] = []


class _ParseTimeout(BaseException):
    """The parse ran past ``_PARSE_LIMIT_S``. A BaseException on purpose: the
    gate's readers catch ``Exception`` (``premise_gate._bug_form_headings`` does),
    and a swallowed timeout would let a half-finished read decide the verdict."""


def _on_alarm(_signum, _frame):
    raise _ParseTimeout


#: After the first alarm, the timer fires again this often until it is cancelled.
#: An alarm that lands in a weakref callback or a ``__del__`` is reported as
#: "Exception ignored" and dropped (MEASURED on CI 2026-12-10: the hostile body
#: then ran 2.1 s against a 0.2 s limit); the next alarm ends the parse.
_ALARM_REPEAT_S = 0.05


def _summary_message(chars: int) -> str:
    """The fix for a body whose summary is missing or too short, for the agent."""
    return (
        f"The body has {chars} characters of prose before its first section heading "
        f"(What happens, Expected, Premise checks or Verification; all of it, when it has "
        f"none); an issue opens with a summary of at "
        f"least {pg.SUMMARY_MIN_CHARS}.\n"
        "Start the body with a plain-words summary: what is wrong or wanted, who or what "
        "it affects, and what fixing it looks like, in a sentence or a short paragraph "
        "or two. The premise answers support the issue; they are not the issue, and "
        "anything the form has no slot for is lost without the summary. A `## Summary` "
        "heading over it is fine. The body's shape: `## Summary`, `## What happens`, "
        "`## Expected`, then `## Premise checks` (.claude/docs/premise-check.md, \"An "
        "issue opens with a summary\").\n"
    )


def _sections_text(issue: dict, body: str) -> str:
    """The sections block's fix message, or "" when the body has them."""
    missing = pg.sections_short(issue)
    return pg.sections_message(missing, body) if missing else ""


def _bounded_owed_message(
    issue: dict,
) -> tuple[str, bool, int | None, str, list[str] | None] | None:
    """``(pg.owed_message(issue), pg.summary_short(issue), pg.summary_chars(body),
    the sections message or "", the Evidence problems)``, parsing each text once and
    within what is left of ``_PARSE_LIMIT_S``; None when the clock ran out (could not
    check).

    SIGALRM: the hook runs in the main thread, and markdown-it is pure Python, so the
    signal lands between bytecodes. The timer is cancelled and the previous handler
    restored on every path."""
    global _parse_spent  # noqa: PLW0603
    left = _PARSE_LIMIT_S - _parse_spent
    if left <= 0:
        return None
    started = time.monotonic()
    previous = signal.signal(signal.SIGALRM, _on_alarm)
    try:
        try:
            signal.setitimer(signal.ITIMER_REAL, left, _ALARM_REPEAT_S)
            with plan_doc.reuse_parses():
                body = issue.get("body") or ""
                return (
                    pg.owed_message(issue),
                    pg.summary_short(issue),
                    pg.summary_chars(body),
                    _sections_text(issue, body),
                    _evidence_problems(issue, body),
                )
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except _ParseTimeout:
        return None
    finally:
        signal.signal(signal.SIGALRM, previous)
        _parse_spent += time.monotonic() - started


def _load() -> None:
    global sp, pg, plan_doc, discarded_write, pr_body_reader, issue_labels, issue_evidence  # noqa: PLW0603
    import plan_doc as _plan_doc  # noqa: PLC0415
    import pr_body_reader as _pr_body_reader  # noqa: PLC0415
    import shell_parse as _sp  # noqa: PLC0415

    scripts = os.path.dirname(_HOOKS)
    if scripts not in sys.path:
        sys.path.append(scripts)  # after the hooks dir, so sibling names stay hooks'
    import issue_evidence as _issue_evidence  # noqa: PLC0415
    import issue_labels as _issue_labels  # noqa: PLC0415
    import premise_gate as _pg  # noqa: PLC0415

    sp, pg, plan_doc, pr_body_reader = _sp, _pg, _plan_doc, _pr_body_reader
    issue_labels, issue_evidence = _issue_labels, _issue_evidence
    try:  # binds the module global (declared above)
        import discarded_write  # noqa: PLC0415
    except Exception:  # noqa: BLE001 — the note is cosmetic; the block must still land
        discarded_write = None


def __getattr__(name: str):
    """The body reader's cap and file reader, read through this module as before.

    The reader loads lazily (``_load``), like the parsers, so a broken copy of it
    degrades only a named create; these two names stay readable here for callers
    that read them from this module."""
    if name in ("_MAX_BODY_BYTES", "_read_body"):
        import pr_body_reader as _pr_body_reader  # noqa: PLC0415

        return getattr(_pr_body_reader, name)
    raise AttributeError(name)


def _canonical() -> str | None:
    """The configured public repo as lower-case ``owner/repo``, or None.

    Same source and test seam as ``git_push_guard._canonical_public_repo``."""
    override = os.environ.get("_TEST_CANONICAL_PUBLIC_REPO")
    if override is not None:
        return _slug(override) if override.strip() else None
    try:
        import yaml  # noqa: PLC0415

        cfg = yaml.safe_load(Path("~/.genesis/config/genesis.yaml").expanduser().read_text()) or {}
        gh = cfg.get("github") or {}
        user, repo = (gh.get("user") or "").strip(), (gh.get("public_repo") or "").strip()
        return _slug(f"{user}/{repo}") if user and repo else None
    except Exception:  # noqa: BLE001 — no readable config enforces nothing
        return None


def _slug(value: str) -> str | None:
    """A github.com ``owner/repo`` (lower case) from a ``-R`` value or a remote URL."""
    v = value.strip()
    if not v or "$" in v or "`" in v:
        return None
    if v.startswith("git@github.com:"):
        v = "github.com/" + v[len("git@github.com:") :]
    v = v.split("://", 1)[-1]
    parts = [p for p in v.split("/") if p]
    if len(parts) == 3:
        if parts[0].rsplit("@", 1)[-1].lower() not in ("github.com", "www.github.com"):
            return None
        parts = parts[1:]
    if len(parts) != 2:
        return None
    repo = parts[1][:-4] if parts[1].endswith(".git") else parts[1]
    return f"{parts[0]}/{repo}".lower()


def _cwd_targets(cwd: str, canonical: str) -> bool:
    """Whether gh, run in ``cwd`` with no ``-R``, would file in ``canonical``.

    Read from git config, locally. A ``gh repo set-default`` choice (``gh-resolved``)
    decides; otherwise EVERY remote must name the canonical repo, because gh files
    in one of them and which one (a fork clone's ``upstream`` before ``origin``) is
    not modelled here. The hook's environment is passed through unchanged (the
    ``genesis-hook`` launcher has already scrubbed ``GIT_DIR`` and the other
    location variables, and keeps ``GIT_CONFIG_*``), so git reads the config gh
    would. A read that fails or outlasts ``_GIT_CONFIG_TIMEOUT_S`` is unknown."""
    try:
        out = subprocess.run(
            ["git", "-C", cwd, "config", "--get-regexp", r"^remote\."],
            capture_output=True,
            text=True,
            check=False,
            timeout=_GIT_CONFIG_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    if out.returncode != 0:
        return False
    urls: dict[str, str] = {}
    chosen = []
    for line in out.stdout.splitlines():
        key, _, value = line.partition(" ")
        name, _, attr = key[len("remote.") :].rpartition(".")
        if attr == "url":
            urls[name] = value
        elif attr == "gh-resolved":
            if value != "base":
                return False  # an OWNER/REPO value is where gh files; not read here
            chosen.append(name)
    names = chosen or list(urls)
    return bool(names) and all(_slug(urls.get(n, "")) == canonical for n in names)


def _positions(text: str, segments) -> list[int | None]:
    """Where each segment's raw text starts in ``text``, or None if not found.

    The cursor moves past a segment unless the next one is nested inside it, so a
    phantom line is never matched to an earlier quoted copy of itself."""
    out: list[int | None] = []
    cursor = 0
    for i, seg in enumerate(segments):
        idx = text.find(seg.raw, cursor) if seg.raw else -1
        if idx < 0:
            out.append(None)
            continue
        out.append(idx)
        nested = i + 1 < len(segments) and segments[i + 1].depth > seg.depth
        cursor = idx + 1 if nested else idx + len(seg.raw)
    return out


def _judge_create(k, seg, inv, segments, positions, text, openers, heredoc, cwd, raw):
    """The block reason for one create segment, or None (pass)."""
    pos = positions[k]
    if openers and (pos is None or any(o < pos for o in openers)):
        return None  # possibly a heredoc body line, not a command
    argv = seg.argv
    if inv.unmodelled or inv.positionals or sp.gh_requests_help(argv):
        return None
    opts = sp.gh_option_values(argv, _OPTIONS)
    names = {n for n, _ in opts}
    if sp.gh_bool(opts, _WEB) is not False or sp.gh_bool(opts, _EDITOR) is not False:
        return None  # a browser or an editor files nothing here; a non-bool value fails
    if names & _NO_FILING or not names & _TITLE:
        return None  # without a terminal gh refuses these, and a create with no title
    canonical = _canonical()
    if not canonical or "GH_HOST" in os.environ or "GH_HOST" in text:
        return None
    earlier = segments[:k]
    if any(s.exe in _REDEFINERS or s.exe.endswith("()") for s in earlier):
        return None  # `gh` may be a function or an alias by now
    cwd_known = pr_body_reader.cwd_known(segments, k, cwd)
    repos = [v for n, v in opts if n in ("-R", "--repo")]
    if repos:
        if _slug(repos[-1] or "") != canonical:
            return None
    else:
        remote_steps = any(
            (s.exe == "git" and ("remote" in s.argv[1:] or "config" in s.argv[1:]))
            or (s.exe == "gh" and getattr(sp.gh_command(s.argv), "group", "") == "repo")
            for s in earlier
        )
        moved = "GH_REPO" in os.environ or _TARGET_ASSIGNMENT.search(text)
        if moved or remote_steps or not cwd_known:
            return None
        if not _cwd_targets(cwd, canonical):
            return None
    labels: list[str] = []
    for n, v in opts:
        if n in ("-l", "--label"):
            if v is None or any(c in v for c in _UNREAD_LABEL_CHARS):
                return None
            # gh matches a name to the repo's label case-insensitively: `Bug` files `bug`
            labels += [
                pg.BUG_LABEL if x.strip().casefold() == pg.BUG_LABEL else x.strip()
                for x in v.split(",")
            ]
    where = f"`gh issue {inv.subcommand}` (segment {k + 1} of {len(segments)} in this command)"
    found = pr_body_reader.body(opts, k, seg, segments, raw, cwd_known, cwd, heredoc)
    titles = [v or "" for n, v in opts if n in _TITLE]
    advisory = _gates_advisory(labels, "\n".join(titles), found[0] if found else "", where)
    if advisory:
        _advisories.append(advisory)
    label_reason = _label_reason(labels, found[0] if found else None, where)
    if found is None or plan_doc._parser() is None:
        # Without the body, or without markdown-it (the server reads the answers with
        # it; line rules can differ), only the labels are judged.
        return label_reason
    issue = {
        "body": found[0],
        "labels": labels,
        "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    read = _bounded_owed_message(issue)
    if read is None:
        _unchecked.append(
            f"Premise check did not run for `gh issue {inv.subcommand}` (segment {k + 1} of "
            f"{len(segments)} in this command): reading the answers in the body (from "
            f"{found[1]}) outlasted this hook's {_PARSE_LIMIT_S:g} s parse limit, so it was "
            f"not checked. The server gate still labels it `{pg.MISSING_LABEL}`, "
            f"`{pg.SUMMARY_LABEL}` or `{pg.SECTIONS_LABEL}` if anything is owed; after "
            "filing, `python3 scripts/premise_gate.py check <number>` shows the premise "
            "answers it reads."
        )
        return label_reason
    message, short, chars, sections, evidence = read
    evidence_reason = _evidence_reason(evidence, where, found[1])
    if not message and not short and not sections and not evidence_reason:
        return label_reason
    parts = []
    if message:
        parts.append(
            f"BLOCKED (issue premise check): {where} would publish an issue without the "
            f"answers the premise gate requires; it labels such an issue "
            f"`{pg.MISSING_LABEL}` (body read from {found[1]}):\n"
            + message
            + "After filing, `python3 scripts/premise_gate.py check <number>` shows what "
            "the gate reads."
        )
    if short:
        parts.append(
            f"BLOCKED (issue summary first): {where} would publish an issue with no "
            f"summary ahead of its first section heading (body read from {found[1]}).\n"
            + _summary_message(chars)
        )
    if sections:
        parts.append(
            f"BLOCKED (issue sections): {where} would publish an issue without its "
            f"narrative sections; the server labels such an issue `{pg.SECTIONS_LABEL}` "
            f"(body read from {found[1]}).\n" + sections
        )
    if evidence_reason:
        parts.append(evidence_reason)
    if label_reason:
        parts.append(label_reason)
    return "\n\n".join(parts)


def _gates_advisory(labels: list[str], title: str, body: str, where: str) -> str | None:
    """The area:gates NOTE for this create, never a block (``issue_gates_note.gates_note``,
    shared with the filing script)."""
    with contextlib.suppress(Exception):
        import issue_gates_note  # noqa: PLC0415 - scripts/ is on sys.path after _load

        note = issue_gates_note.gates_note(labels, title, body, pg.MAINTAINER_AREAS)
        if note:
            return f"NOTE (issue area): {where} {note}"
    return None


def _evidence_problems(issue: dict, body: str) -> list[str] | None:
    """``issue_evidence.problems`` for the body. A defect (``kind:defect`` or
    ``bug``, or a Verification section) also owes a Cause line, and so does a
    bug-form body with no ``kind:`` label, which ``_label_reason`` accepts as
    ``kind:defect`` (``issue_labels.derived``). ``issue_evidence.is_defect`` is
    that rule, shared with the after-filing advisory."""
    defect = issue_evidence.is_defect(issue.get("labels") or [], body)
    return issue_evidence.problems(body, defect=defect)


def _evidence_reason(found: list[str] | None, where: str, source: str) -> str | None:
    """The block for a body whose Evidence section is missing or malformed, or
    None. The server never applies this rule (it cannot tell an agent filing from
    the owner or a contributor), so there is no server label to name."""
    if not found:
        return None
    return (
        f"BLOCKED (issue evidence): {where} would publish an issue that does not say "
        f"whether its problem was seen in real operation (body read from {source}):\n"
        + issue_evidence.message(found)
    )


def _label_reason(labels: list[str], body: str | None, where: str) -> str | None:
    """The block for a create whose labels miss an axis (``issue_labels``), or None.
    An unreadable label file blocks nothing: it is noted as unchecked, and the
    server's ``labels-missing`` stays the backstop."""
    try:
        axes = issue_labels.load()
    except issue_labels.LabelConfigError as exc:
        _unchecked.append(
            f"Required-label check did not run for {where}: {exc}. The server gate "
            f"still labels the issue `{pg.LABELS_FLAG}` if an axis is missing."
        )
        return None
    bug_form = body is not None and pg.is_bug_form(body)
    owed = issue_labels.gaps(
        [*labels, *issue_labels.derived(labels, axes, bug_form=bug_form)], axes
    )
    if not owed:
        return None
    unread = (
        ""
        if body is not None
        else "The body could not be read here, so a bug-form body was not recognised: "
        "a bug report passes `-l bug` or a `kind:` label.\n"
    )
    return (
        f"BLOCKED (issue labels): {where} would publish an issue without its required "
        f"labels; the server labels such an issue `{pg.LABELS_FLAG}`.\n"
        + issue_labels.message(owed, axes)
        + unread
    )


def _judge(command: str, cwd) -> list[str]:
    excised = sp.excise_data_heredoc(command)
    text, heredoc = (excised[0], excised[1]) if excised else (command, None)
    segments, blind = sp.analyze_checked(text)
    if blind is not None or not segments:
        return []
    # An excised command keeps only the opener it proved; every other `<<` is unconsumed.
    openers = [] if excised else [m.start() for m in _HEREDOC_OPENER.finditer(text)]
    positions = _positions(text, segments)
    reasons = []
    for k, seg in enumerate(segments):
        if seg.exe != "gh" or seg.verb_unresolved:
            continue
        inv = sp.gh_command(seg.argv)
        if (
            inv is None
            or inv.group != "issue"
            or inv.subcommand not in sp.GH_ISSUE_CREATE_SUBCOMMANDS
        ):
            continue
        reason = _judge_create(
            k, seg, inv, segments, positions, text, openers, heredoc, cwd, command
        )
        if reason:
            reasons.append(reason)
    return reasons


def _say_unchecked(context: str) -> None:
    """The could-not-check note on the ALLOW path. Claude Code drops an exit-0
    hook's stderr, so it goes out as ``additionalContext`` (as ``issue_dup_advisory``
    says its own could-not-check). Cosmetic: a failure here never changes exit 0."""
    with contextlib.suppress(Exception):
        from hook_output import print_json_bounded  # noqa: PLC0415

        print_json_bounded(
            {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": context}},
            text_keys=("hookSpecificOutput.additionalContext",),
        )


def main() -> int:
    if _dispatched():
        return 0
    payload = read_payload()
    command = field(payload, "command")
    if not all(p.search(command) for p in _PREFILTER):
        return 0
    try:
        _load()
    except Exception as exc:  # noqa: BLE001 — degraded_exit decides; it never returns
        sys.stdin = io.StringIO(json.dumps(payload))  # it reads the payload itself
        degraded_exit("issue_premise_gate", gated=_DEGRADED_GATED, exc=exc)
    if discarded_write is not None:
        with contextlib.suppress(Exception):  # a raise here would exit 1 = NON-blocking
            discarded_write.remember(command)
    global _parse_spent  # noqa: PLW0603
    _parse_spent = 0.0
    _unchecked.clear()
    _advisories.clear()
    try:
        reasons = _judge(command, payload.get("cwd"))
    except Exception:  # noqa: BLE001 — could not check: the server label is the backstop
        return 0
    if not reasons:
        if _unchecked or _advisories:
            _say_unchecked("\n\n".join(_advisories + _unchecked))
        return 0
    print("\n\n".join(reasons + _advisories + _unchecked), file=sys.stderr)
    if discarded_write is not None:
        with contextlib.suppress(Exception):
            discarded_write.warn()  # a compound's earlier steps did not run either
    return 2


if __name__ == "__main__":
    sys.exit(main())
