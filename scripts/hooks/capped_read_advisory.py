#!/usr/bin/env python3
"""PreToolUse advisory: a ``gh`` listing is ALREADY capped before you ask.

ADVISORY ONLY. Exit 0 always, never blocks, fails open. The enforcement points
for bad counts are the reader's own discipline (CLAUDE.md, "A truncated listing
is not absence") -- this hook exists because that rule sits on the READER end
and asks you to notice an under-read at exactly the moment its own closing
sentence says you will not, because an under-read is indistinguishable from a
clean result.

THE DEFECT THIS EXISTS FOR (measured 2026-09-14): a session ran
``gh pr list --limit 30``, got exactly 30 rows, and reported "the repo has 30
open PRs". The real number was 78. It had not chosen a small number -- ``gh pr
list`` DEFAULTS to ``--limit 30``, so the command was behaviourally identical to
passing no flag at all. That is the case with no cue in it: when you type a
limit you know you limited something, and when you do not, nothing in the
command tells you a cap is already in force.

So this fires on the UNFLAGGED listing, which is the half you cannot feel, and
stays silent when you passed a limit yourself.

WHY PRE- AND NOT POST-EXECUTION. A post-hoc detector would compare the returned
record count against the limit and fire on saturation. That was measured and
rejected: across 1,168 transcripts / 79,841 Bash calls, saturation
(``n >= limit``) occurred 877 times, but 814 of those (93%) were compound
commands whose stdout is the concatenation of several commands, where the record
count means nothing and the hook would have to stay silent anyway. The
defensible fire set was 63 -- about one per twenty sessions -- for a record
counter, a JSON-shape table, an output-attribution guard and per-query dedup.
The pre-flight form needs none of that, reads no output, and has no attribution
problem, because it is a statement about the COMMAND rather than about a result.

NAMED GAPS, so this is not read as covering more than it does:
  * An explicit ``--limit`` that actually narrows or widens the read is out of
    scope -- the write-side rule in CLAUDE.md covers the limit you chose. A limit
    equal to gh's own default IS in scope, because it changed nothing.
  * A gh ALIAS that expands to a listing (``gh prs`` for ``gh pr list``) is a
    miss: the alias name is one word, so no (group, sub) resolves.
  * ``| head``, ``head -N`` and ``grep -m N`` are out of scope. Measured: they
    are 30% of all Bash calls and saturate by construction, so including them
    was a 13x noise increase for a class that is a deliberate preview.
  * SQL ``LIMIT n`` is out of scope: counting its result is unreliable across
    clients, which is the noise risk, not a claim that the semantics differ.
  * A ``gh`` call inside ``python -c`` or another embedded string is invisible
    here -- the limit is not in argv.
  * A subcommand with no entry in the defaults table is silent, never guessed --
    and THE TABLE IS INCOMPLETE, which is the largest open gap here. MEASURED on
    gh 2.98.0: ``label list``, ``org list``, ``project list``, ``project
    item-list``, ``ruleset list`` and ``codespace list`` all advertise
    ``--limit int ... (default 30)`` and are absent from the table, so
    ``gh label list`` can produce exactly the false count this hook exists to
    prevent. Hand-listing the rest would be a second copy that drifts the same
    way the first did; the fix is to DERIVE the inventory from ``gh help
    reference`` so the drift test detects a newly capped command instead of only
    re-checking rows already present. Tracked as issue #2064 rather than done
    here, because it changes the drift test rather than the table.
  * An UNMODELLED value-taking flag placed BEFORE the leaf subcommand is a miss.
    Modelled flags in ``shell_parse._GH_FLAG_TABLE`` now resolve through
    ``gh_command`` (MEASURED: ``gh pr --state open list``, ``gh issue --label
    bug list`` and ``gh run --workflow w list`` all fire with their table caps,
    and ``gh pr --limit 5 list`` stays silent). An unmodelled flag such as
    ``gh pr --brand-new-flag x list`` still resolves the subcommand to ``x``
    and stays silent because ``_listing_target`` does not consult
    ``inv.unmodelled``. The failure direction is SILENCE, which is the status
    quo; left open deliberately.
  * A limit inside a short-flag CLUSTER is a miss in the other direction.
    CONFIRMED: ``gh pr list -dL200`` runs and really fetches 200, but ``-dL200``
    is not read as a limit, so the hook advises about a cap that is not in force.
    A modelled cluster is decidable from both the BOOL and VALUE halves of
    ``shell_parse._GH_FLAG_TABLE`` (e.g. ``-d`` in BOOL and ``-L`` in VALUE for
    ``("pr", "list")``), so this is not a modelling limit; it is left open
    because it costs a line of noise on a spelling with zero occurrences in the
    177,949-command replay.
  * ``--help`` or ``--web`` appearing as a flag VALUE silences a real listing.
    MEASURED: ``gh issue list --search '--web'`` goes quiet, because the non-data
    check scans the whole argv rather than only flag POSITIONS. The shared flag
    table (``shell_parse._GH_FLAG_TABLE``) models value-taking flags per
    subcommand, so this is a scope choice rather than a missing grammar model
    (tracked separately in #2330), and the spelling has zero occurrences in the
    177,949-command replay. Direction is SILENCE, recorded here so it is not a
    surprise.
  * ``_explicit_limit`` likewise does not skip flag VALUES, so a literal
    ``--limit`` sitting in another flag's value is read as a limit. MEASURED:
    ``gh pr list --jq --limit`` goes silent, and ``gh pr list --template -L30``
    fires claiming a default was restated when no limit was passed. Pre-existing
    and tracked separately in #2330; now a scope choice rather than a missing
    flag-grammar model, noted because the last-wins rewrite touched this
    function without closing it.
  * A blind parse is REPORTED rather than guessed at. ``analyze_checked`` returns
    no segments at all when a bound stops the parse, so the hook would otherwise
    fall silent on exactly the commands it cannot see -- see ``_blind_advisory``.
    MEASURED over 177,949 real Bash calls: 287 gh-bearing commands (1.46% of the
    19,607 gh-bearing ones) report a blind spot, and ZERO of those were
    bounds-induced. So the silence this closes is CONSTRUCTIBLE rather than
    observed, which is why the lock on it is structural
    (``test_untokenizable_probe``) rather than a rate. That measurement predates
    the parser reporting a LINE CONTINUATION as a bounds-type blind spot, which is
    ordinary input; a continued command now gets a one-line note per command
    instead of the once-per-session block (``_unreadable_listing_note``).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hook_input import field, read_payload, session_id, session_path, tool_input  # noqa: E402
from hook_output import DEFAULT_BUDGET, emit_cost, print_json_bounded  # noqa: E402
from shell_parse import (  # noqa: E402
    BlindSpot,
    analyze_checked,
    gh_command,
    mentions,
    rewrites_before_running,
)


def _envelope(context: str) -> dict:
    """The PreToolUse advisory envelope. One spelling, so it cannot drift.

    PreToolUse reaches the model ONLY through this nested shape -- a bare
    top-level ``additionalContext`` is silently discarded, and stderr on exit 0
    is read as "no objection" and never shown.
    """
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": context,
        }
    }

_GENESIS_DIR = Path.home() / ".genesis"

#: Cheap prefilter before the (comparatively slow) shell parse. This hook runs
#: on EVERY Bash call, and a bare "gh" substring matches "through", "right" and
#: "high", so an untightened check sent nearly every command through analyze().
#: Excluding a non-word "gh" cannot hide a real invocation: argv[0] basename
#: would not be "gh" in those cases either.
#: NOTE the lookbehind excludes word chars and "-" but NOT "/": an absolute
#: invocation (/usr/bin/gh pr list) must still reach the parser, since
#: seg.exe resolves on the BASENAME and would match.
_GH_WORD = re.compile(r"(?<![\w-])gh(?![\w-])")

#: Per-subcommand default caps, MEASURED by reading ``gh <group> <sub> --help``
#: on gh 2.98.0 (2026-08-20) and parsing its own "(default N)". They are NOT
#: uniform -- run list is 20, workflow list 50, gist list 10 -- which is exactly
#: why they cannot be carried in anyone's head. A drift test re-reads --help and
#: fails when gh changes one, so this table is checked rather than trusted.
_GH_DEFAULT_LIMITS: dict[tuple[str, str], int] = {
    ("pr", "list"): 30,
    ("issue", "list"): 30,
    ("run", "list"): 20,
    ("release", "list"): 30,
    ("repo", "list"): 30,
    ("workflow", "list"): 50,
    ("gist", "list"): 10,
    ("cache", "list"): 30,
    ("search", "repos"): 30,
    ("search", "issues"): 30,
    ("search", "prs"): 30,
    ("search", "code"): 30,
    ("search", "commits"): 30,
}

#: The GitHub Search API's hard result ceiling, which gh enforces CLIENT-SIDE.
#: MEASURED on gh 2.98.0: ``gh search prs --limit 1500`` is REFUSED outright with
#: "`--limit` must be between 1 and 1000". That breaks the generic remedy for the
#: five ``search`` rows of the table above: "re-run with a limit ABOVE the number
#: you expect" is UNFOLLOWABLE once you expect 1000 or more, so those targets need
#: their own way out (narrow the query and sum the slices) rather than a limit
#: bump gh will reject. Same failure shape as the --paginate defect below: a
#: remedy that was executed against one subcommand and generalised to thirteen.
_SEARCH_CEILING = 1000

#: Non-data execution modes. `--help` prints usage and `--web` opens a browser;
#: neither returns a CLI result whose count anyone could state, so an advisory
#: about a cap is noise AND it would burn the target's once-per-session dedup
#: slot before the first real listing.
#:
#: LONG FORMS ONLY. The short spellings are NOT uniform across the table --
#: MEASURED on gh 2.98.0, ``-w`` is ``--web`` on ``pr list`` / ``issue list`` /
#: ``search prs`` (BOOL half of ``shell_parse._GH_FLAG_TABLE``) but
#: ``--workflow string`` on ``run list`` (VALUE half of the same table), so
#: treating ``-w`` unconditionally as non-data would silence
#: ``gh run list -w ci.yml``, a real capped listing, in the one direction this
#: hook exists to prevent. Since ``shell_parse._GH_FLAG_TABLE`` already models
#: ``-w`` per subcommand as a dict lookup, keeping this set restricted to
#: unambiguous long flags is a scope choice rather than a modelling limit.
#: The cost is a redundant advisory on the short spellings, which is noise.
_NON_DATA_FLAGS = {"--help", "--web"}

#: Pagination would mean the read is NOT capped. MEASURED on gh 2.98.0: NO entry
#: in _GH_DEFAULT_LIMITS accepts either flag -- both are `gh api`-only and `gh api`
#: has no table entry -- so this branch is currently UNREACHABLE and is kept as
#: forward-compat if gh ever adds pagination to listings. An earlier comment here
#: called it "the single largest false-positive source on gh argv"; that was false.
#: Do not restore that claim without re-measuring.
_PAGINATION_FLAGS = {"--paginate", "--slurp"}

#: Dedup is per (group, sub) and the key space is EXACTLY len(_GH_DEFAULT_LIMITS),
#: so per-target dedup already bounds a session. This is a floor over that key
#: space, never a runaway brake: set BELOW the table size it silences the TAIL of
#: the table -- a session that listed 8 kinds would go permanently quiet for every
#: `gh search` subcommand, which are the listings with no independent denominator.
#: +1 for the "parse was incomplete" key, which is not a table target but shares
#: this key space. Set it to the table size exactly and that key would be the one
#: silenced, which is the same tail-silencing defect one row over.
_MAX_FIRES_PER_SESSION = len(_GH_DEFAULT_LIMITS) + 1

#: Dedup key for the blind-parse advisory. It cannot collide with a target key,
#: and the reason is stronger than the one first written here ("no gh group is
#: named with a colon", which is a fact about gh rather than about this code):
#: target keys are only ever minted for members of _GH_DEFAULT_LIMITS, since
#: _hits drops every target with no table entry. So the key space is exactly the
#: table plus this one, and a collision would require adding a literal
#: ("parse", "incomplete") row to the table.
#:
#: ONE key for all FIVE BlindSpot causes, deliberately: an early untokenizable
#: apostrophe therefore spends the slot a later bounds-induced blind spot would
#: have used. MEASURED over 177,949 commands, 0 were bounds-induced, so the cost
#: is nil today -- recorded as a decision rather than left as an oversight.
_BLIND_KEY = "parse:incomplete"


def _explicit_limit(argv: list[str]) -> int | bool | None:
    """The limit the caller set, in any spelling gh accepts.

    Returns the parsed int when recoverable, ``True`` when a limit was clearly
    set but unparseable, and ``None`` when none was set. The VALUE matters: a
    limit equal to gh's own default changed nothing, and that is precisely the
    shape of the incident this hook exists for.

    LAST occurrence wins, because gh's flag parser (pflag) is last-value-wins.
    Returning the FIRST made ``--limit 30 --limit 200`` advise that the read was
    capped at 30 when it fetches 200 -- a factually false advisory -- while the
    reverse order stayed silent on a read that really was capped. That shape
    arises from composing a base command with a later override, not from anyone
    typing two limits on purpose.
    """
    toks = argv[1:]
    found: int | bool | None = None
    for i, tok in enumerate(toks):
        if tok in ("--limit", "-L"):
            nxt = toks[i + 1] if i + 1 < len(toks) else ""
            try:
                found = int(nxt)
            except ValueError:
                found = True
            continue
        for pre in ("--limit=", "-L="):
            if tok.startswith(pre):
                try:
                    found = int(tok[len(pre) :])
                except ValueError:
                    found = True
                break
        else:
            # Glued: -L30, and -L-1. A SIGN is still an explicit limit -- an
            # earlier isdigit() check read -L-1 as "no limit set" and
            # false-fired.
            if len(tok) > 2 and tok[:2] == "-L" and tok[2:].lstrip("+-").isdigit():
                found = int(tok[2:])
    return found

def _listing_target(argv: list[str]) -> tuple[str, str] | None:
    """The ``(group, subcommand)`` of a gh listing call, else None.

    Skips flags and the values of value-taking flags, so
    ``gh --repo o/r pr list`` and ``gh pr -R o/r list`` both resolve.
    """
    inv = gh_command(argv)
    if inv is None or inv.subcommand is None:
        return None
    group, leaf = inv.group, inv.subcommand
    # gh ships `ls` as a BUILT-IN alias of `list` for every non-search list family
    # in the table, and those invocations carry the identical default cap. Without
    # this the walker resolves ("pr", "ls"), finds no row, and `gh pr ls` -- a
    # spelling people actually type -- goes SILENT. Distinct from the documented
    # user-alias gap, which is one word and cannot resolve a (group, sub) pair at
    # all. Scoped to groups already in the table, so it invents no coverage: if a
    # group has no `list` row, normalising its `ls` changes nothing.
    if leaf == "ls" and (group, "list") in _GH_DEFAULT_LIMITS:
        leaf = "list"
    return group, leaf


def _state_path(sid: str):
    """Where this session's already-advised keys live, or None if unsafe.

    The None branch is currently UNREACHABLE: session_id() already substitutes
    "unknown" for an unsafe id, and that is a valid path component. The real
    behaviour for an id-less run is that all such invocations share one
    "unknown" bucket. Kept as a guard; NOT a live invariant to rely on.
    """
    return session_path(_GENESIS_DIR / "sessions", sid, "capped-read-advisories")


def _fired_keys(sid: str) -> set[str]:
    """Read the already-advised keys. PURE -- it records nothing.

    Separating the READ from the WRITE is the whole point. The previous
    ``_already_fired`` did both in one call, so a key was recorded at the moment
    it was CONSIDERED rather than when its advisory was actually delivered. That
    is a permanent silence whenever the two diverge, and they did: MEASURED, a
    command carrying all 13 table targets plus an unparseable span recorded 14
    keys while the bounded writer trimmed the 14th block away entirely, after
    which every genuinely blind command in that session was silent.
    """
    path = _state_path(sid)
    if path is None or not path.exists():
        return set()
    try:
        return set(path.read_text(encoding="utf-8").splitlines())
    except OSError:
        return set()


def _record(sid: str, keys: list[str]) -> None:
    """Record ONLY the keys whose advisory actually went out."""
    path = _state_path(sid)
    if path is None or not keys:
        return
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = _fired_keys(sid)
        path.write_text(
            "\n".join([*existing, *(k for k in keys if k not in existing)]) + "\n",
            encoding="utf-8",
        )


def _cap_summary() -> str:
    """The defaults table as prose, DERIVED rather than restated.

    A second hand-written copy of these numbers is a copy the drift test does
    not check: it re-reads ``gh --help`` against ``_GH_DEFAULT_LIMITS`` only, so
    a hardcoded sentence would keep naming a cap that had already moved. Deriving
    it puts both copies behind the one detector.
    """
    by_cap: dict[int, list[str]] = {}
    for (group, _sub), cap in _GH_DEFAULT_LIMITS.items():
        groups = by_cap.setdefault(cap, [])
        if group not in groups:
            groups.append(group)
    return ", ".join(
        f"{'/'.join(groups)} {cap}" for cap, groups in sorted(by_cap.items(), reverse=True)
    )


def _advisory(group: str, sub: str, cap: int, *, redundant: bool) -> str:
    """The advisory text.

    The REMEDY is as load-bearing as the detection, and it is the half nothing
    tests. An earlier draft said "pass a limit you chose or --paginate" --
    but --paginate is a `gh api`-only flag, and MEASURED on gh 2.98.0 all 13
    subcommands in the table reject it with "unknown flag: --paginate". Taking
    that advice would have replaced the model's 30 rows with an error.

    TWO further remedy defects, from the same root cause and found the same way
    (by executing the text rather than reading it), are fixed here:

    * The remedy was executed against ``gh pr list`` and generalised to all
      thirteen rows. It does not hold for the five ``search`` rows, whose
      --limit is refused above :data:`_SEARCH_CEILING` -- so they get their own
      escape rather than advice gh will reject.
    * "the honest form is 'at least N'" was stated UNCONDITIONALLY, when it is
      true only of a SATURATED read. Correct as far as it went -- but the
      correction that followed it, "a short result is the TRUE count", was
      itself FALSE and is the premise this text no longer makes. The saturated
      half survives; the short half does not.

    THE CLAIM THAT WAS DELETED, and why no carve-out replaced it. A short read is
    not proof of completeness, because GitHub shortens a response for reasons the
    command cannot see: a FILTERED ``gh run list`` is served by the workflow-runs
    endpoint (at most 1,000 results for such a search); ``gh pr list --search``
    and ``gh issue list --search`` route through GitHub search and stop at 1,000;
    and a TIMED-OUT ``gh search`` returns fewer rows than asked for with
    ``incomplete_results: true``. Three consecutive review rounds each found
    another family where one sentence failed, so the sentence went rather than
    gaining a fourth exception.

    THE STANDARD THAT REPLACES "executed against the live tool", which is what an
    earlier docstring claimed while only one subcommand had ever been tried:
    every branch of this text is executed against EVERY family it addresses.
    Note what that standard could NOT catch, recorded because it is the honest
    limit: the date-slice escape was RUN, and each slice came back short of its
    own limit -- which was then read as "provably complete". Executing a remedy
    shows it does not ERROR. It does not show the INFERENCE drawn from its output
    is sound, and here the inference was the defect.
    """
    if redundant:
        lead = (
            f"[capped read] `--limit {cap}` is exactly `gh {group} {sub}`'s DEFAULT, so it "
            f"changed nothing -- this read is capped at {cap} with or without the flag."
        )
    else:
        lead = (
            f"[capped read] `gh {group} {sub}` returns at most {cap} items BY DEFAULT. "
            f"You passed no --limit, so this is already a bounded read and the command "
            f"gives you no cue that it is."
        )
    if group == "search":
        escape = (
            f" `gh search` additionally REFUSES a limit above {_SEARCH_CEILING} "
            f"(\"`--limit` must be between 1 and {_SEARCH_CEILING}\"), so you cannot "
            f"widen past it at all -- narrow the query (by date range, owner or repo) "
            f"and sum the slices."
        )
    else:
        escape = (
            " gh pages internally, so a limit you choose is honoured; --paginate is a "
            "`gh api` flag that these subcommands reject."
        )
    return (
        lead + "\n"
        f'So reading exactly {cap} back supports "at least {cap}", never "{cap}".\n'
        "Raising --limit gets you MORE ROWS. It does not establish COMPLETENESS, and "
        "nothing in this command can: GitHub shortens a response on its own too -- "
        "per-endpoint ceilings, the search ceiling, and a timed-out search that reports "
        "`incomplete_results` -- so a SHORT read is equally consistent with "
        '"that is all of them" and "the server stopped early".' + escape + "\n"
        "If the exact count matters, take it from a source that reports a TOTAL rather "
        "than from the length of a list you asked for -- and check that total is not "
        "itself partial: `gh api` search endpoints return `total_count` NEXT TO "
        "`incomplete_results`, and the count is exact only when that flag is false.\n"
        "For a quick look, ignore this."
    )

def _omission_line(dropped: int) -> str:
    """Said when the output budget cut listings out of THIS advisory.

    Dropping a block is a deferral across commands -- an unrecorded key advises
    again next time -- but the reader only sees THIS one, and a reader handed
    caps for 9 of 13 listings with no cue that 4 went unmentioned can state a
    count from one of the four and never know a block existed. So the omission is
    LOUD. The sibling ``git_discard_guard._fit_whole_notes`` reserves room for
    exactly this line, for exactly this reason.

    Its length is bounded by construction -- one integer no larger than the key
    space -- which is what lets the caller reserve room for it up front instead
    of appending it afterwards and overrunning.
    """
    return (
        f"[capped read] {dropped} more capped listing(s) in this command are NOT "
        f"described above -- this advisory hit its output budget. They were not "
        f"recorded as advised, so running one on its own will describe it."
    )


#: The verbs of every gh read that can come back capped: a listing (`list`, or its
#: alias `ls`), a `search`, and `api`. On a command the parse could not read, a
#: reading that names `gh` and one of these gets a one-line note. The test ONLY
#: ADDS a note: it does not look for gh's grammar (options before the group, the
#: method, which command a flag belongs to), because a text classifier of that
#: grammar missed real reads in review each time it was narrowed (`gh --repo o/r pr
#: list`, `gh api -X GET`, a field on a different command). The note is conditional
#: prose, so on a write it costs one sentence. MEASURED over the 928 continued
#: commands in 86,684 recorded ones: 115 get the note.
_GH_READ_VERB = re.compile(r"\b(?:list|ls|search|api)\b")


def _names_a_gh_read(command: str) -> bool:
    return mentions(command, _GH_WORD, _GH_READ_VERB)


def _unreadable_listing_note(blind: BlindSpot) -> str:
    """One line for a command whose parse was withheld: its own cause and remedy, and
    the one check that holds for every gh read, since no target was resolved."""
    return (
        f"[capped read] This command {blind.cause}, so I could not check the gh read "
        f"in it for a default cap. If you will state a count or an absence from its "
        f"output, get the count from something that reports a TOTAL. For the specific "
        f"check: {blind.hint}."
    )


def _blind_advisory(blind: BlindSpot, *, found_any: bool) -> str:
    """Said when the parse could not see the whole command.

    ``analyze_checked`` returns NO segments at all when a BOUND stopped the parse,
    so on that path this hook would otherwise go silent -- and silence is the exact
    failure it exists to prevent: an unflagged capped read. Bare ``analyze`` cannot
    even report the condition, which is why importing it is refused by
    ``test_untokenizable_probe.TestNoConsumerCanSkipTheChokepoint``.

    THIS BRANCH RESOLVED NO TARGET, so it PRESCRIBES NO MECHANISM. It names the
    ways a gh read can be bounded as WARNINGS, and hands the reader the one check
    that holds for all of them -- fewer rows than you asked for -- rather than a
    remedy it cannot verify applies.

    That shape was arrived at the expensive way. The same root cause -- a remedy
    generalised past the family it was executed against -- produced FIVE defects
    on this file, the last two of them inside the fix for the one before:

    1. ``--paginate`` prescribed; all 13 table subcommands reject it.
    2. ``gh search`` refuses ``--limit`` above :data:`_SEARCH_CEILING`, so "raise
       the limit until the result is short" is unfollowable there.
    3. This branch asserted "every gh listing is capped by default" and
       prescribed ``--limit``. MEASURED: ``gh secret list --limit 100`` answers
       ``unknown flag: --limit``, likewise variable/alias/ssh-key/gpg-key list.
    4. Its replacement said a command with no ``--limit`` line is not capped.
       MEASURED: ``gh api repos/cli/cli/issues --jq length`` returns **30** with
       no such flag -- one PAGE. That sentence certified a capped read as
       complete, which is worse than silence and is the precise failure this
       hook exists to prevent.
    5. Its replacement routed the reader to the command's own ``--help``.
       MEASURED: ``gh search prs --help`` advertises
       ``--limit int ... (default 30)`` and does not mention the 1000 ceiling
       ANYWHERE, so that route hands defect 2 straight back.

    Every one of the five is a branch with no resolved target prescribing a
    mechanism. Naming no mechanism is what makes the class unreachable rather
    than merely fixed again.

    ``found_any`` is not cosmetic. Three of the five blind causes return segments
    alongside the blind spot, so this block and a per-target block are emitted
    TOGETHER -- and saying "I could not check whether it contains a gh listing"
    directly beneath a block that just named one and stated its cap is a message
    contradicting itself in one breath. The claim that survives both cases is
    about what else might be there.
    """
    scope = "another `gh` listing" if found_any else "a `gh` listing"
    return (
        f"[capped read] Part of this command could not be read ({blind.cause}), so I "
        f"may have missed {scope} in it.\n"
        f"gh bounds a read in several unrelated ways and I cannot tell you which "
        f"applies here: a default --limit ({_cap_summary()}); a hard ceiling that "
        f"REFUSES a bigger one (`gh search`, {_SEARCH_CEILING}); and a single PAGE "
        f"for commands with no --limit at all (`gh api` returns 30 without "
        f"`per_page=` or `--paginate`).\n"
        f"So if you will state a count or an absence from this output, do NOT take a "
        f"short result as proof -- GitHub shortens responses on its own too -- and do "
        f"not take a missing --limit flag as proof either. Get the count from something "
        f"that reports a TOTAL.\n"
        f"For a quick look, ignore this."
    )


def _hits(command: str) -> tuple[list[tuple[str, str, int, bool]], object]:
    """Every capped listing in the command, plus why the parse may be incomplete.

    Returns ALL targets rather than the first. A single Bash call such as
    `gh pr list; gh run list` carries two DIFFERENT caps (30 and 20), and
    returning after the first mentioned only one while never even recording the
    second -- so a count drawn from the run listing got no warning at all.
    """
    segments, blind = analyze_checked(command)
    found: list[tuple[str, str, int, bool]] = []
    for seg in segments:
        argv = seg.argv
        if not argv or seg.exe != "gh":
            continue
        if any(t in _PAGINATION_FLAGS for t in argv):
            continue
        if any(t in _NON_DATA_FLAGS for t in argv):
            continue
        target = _listing_target(argv)
        if target is None:
            continue
        cap = _GH_DEFAULT_LIMITS.get(target)
        if cap is None:
            continue
        # The limit test comes AFTER the cap lookup on purpose: a limit EQUAL to
        # gh's own default is a provable no-op, and that is the literal command
        # from this hook's origin story (`gh pr list --limit 30`, reported as
        # "30 open PRs" against a true 78). Staying silent there while claiming
        # to pin that defect was an overreach the review caught.
        explicit = _explicit_limit(argv)
        # bool is a subclass of int and True == 1, so an UNPARSEABLE limit
        # (sentinel True) would read as redundant against a cap of 1. No cap
        # in the table is 1 today, which is an accident rather than a
        # guarantee -- compare only a real int.
        redundant = type(explicit) is int and explicit == cap
        if explicit is not None and not redundant:
            continue
        found.append((target[0], target[1], cap, redundant))
    return found, blind


def _process(payload: dict) -> None:
    command = field(tool_input(payload), "command")
    # The text the shell assembles, so a `gh` word split by a line continuation or
    # by quotes still reaches the parse (`mentions` is widen-only).
    if not command or not mentions(command, _GH_WORD):
        return
    sid = session_id(payload)
    found, blind = _hits(command)

    # A LINE CONTINUATION, or an escape the shell decodes (`rewrites_before_running`),
    # is a bounds-type blind spot, so the parse has no segments
    # and no target: say so for THIS command, in one line, whenever its text names a
    # gh listing. Not recorded per session. The keyed blind block below is spent once
    # per session, and a continuation is ordinary input, so MEASURED in review: after
    # any continued `gh` command spent it, a later continued capped listing got no
    # advisory at all. Re-parsing the join to find the target was tried instead, and
    # review found a new defect in that modelling each round. The real bounds keep the
    # keyed block: they are measured at 0 real commands, so spending it costs nothing.
    if blind is not None and blind.bounds_induced and rewrites_before_running(command):
        if _names_a_gh_read(command):
            print_json_bounded(
                _envelope(_unreadable_listing_note(blind)),
                text_keys=("hookSpecificOutput.additionalContext",),
            )
        return

    seen = _fired_keys(sid)
    pending: list[tuple[str, str]] = []
    for group, sub, cap, redundant in found:
        key = f"{group}:{sub}"
        if key in seen or len(seen) >= _MAX_FIRES_PER_SESSION:
            continue
        seen.add(key)
        pending.append((key, _advisory(group, sub, cap, redundant=redundant)))
    # A blind parse is reported EVEN WHEN a listing was found, because "found
    # something and stopped looking" is precisely what the chokepoint exists to
    # surface: a second listing past the bound would otherwise go unmentioned
    # under cover of an advisory about the first.
    blind_block: tuple[str, str] | None = None
    if blind is not None and _BLIND_KEY not in seen and len(seen) < _MAX_FIRES_PER_SESSION:
        seen.add(_BLIND_KEY)
        blind_block = (_BLIND_KEY, _blind_advisory(blind, found_any=bool(found)))
    if not pending and blind_block is None:
        return

    # Select WHOLE blocks under the budget, rather than letting the writer trim
    # across a block boundary. A key recorded for a block nobody saw is a
    # PERMANENT silence for that key, and the writer trims from the tail, so the
    # last block is destroyed entirely while its key sits on disk. The blind
    # block is RESERVED first: losing "I could not read this command" is worse
    # than losing one target's cap reminder, and it is the cheapest block there
    # is. Whatever does not fit is simply not recorded, so a later command
    # carrying the same target still gets its advisory.
    # Measure the SERIALISED payload, never a sum of raw block lengths.
    # json.dumps escapes every newline and quote, and these blocks are full of
    # both, so per-block arithmetic UNDER-counts and the joined result overruns
    # anyway -- which is the same trim-mid-block defect one layer further in.
    # Caught by its own test rather than by reasoning. Bounded work: at most
    # len(_GH_DEFAULT_LIMITS) + 1 serialisations of a payload under the cap.
    def _fits(texts: list[str]) -> bool:
        return emit_cost(json.dumps(_envelope("\n\n".join(texts)))) <= DEFAULT_BUDGET

    # Room is reserved for BOTH things that get appended after the loop: the
    # blind block, and the omission line that has to be emittable the moment the
    # loop drops anything. Reserving the omission line unconditionally costs at
    # most one target block in the maximal case and makes "say what was dropped"
    # a guarantee rather than a hope -- appending it afterwards could push the
    # payload over budget and reintroduce the trim it exists to explain.
    reserved = [_omission_line(len(pending))]
    if blind_block is not None:
        reserved.append(blind_block[1])

    kept: list[tuple[str, str]] = []
    for key, text in pending:
        if not _fits([t for _k, t in kept] + [text] + reserved):
            break
        kept.append((key, text))
    # The reserved block is fits-CHECKED too, not appended on faith. Exempting it
    # would reintroduce this very defect in the one block the loop exists to
    # protect: an oversized blind block would be trimmed mid-value while its key
    # was recorded, and the session would go permanently silent on blind parses.
    # MEASURED: the blind block alone serialises to 778 against a 9,800 budget,
    # and NEITHER of its two inputs is command-controlled -- blind.cause is a
    # fixed constant in shell_parse and _cap_summary derives from a 13-row table
    # -- so this guard is unreachable BY CONSTRUCTION today and no mutation of it
    # can be made to bite. Recorded rather than dropped, because "unreachable"
    # has a live expiry date: _cap_summary grows with the defaults table, and
    # issue #2064 proposes roughly doubling it.
    if blind_block is not None and _fits([t for _k, t in kept] + [blind_block[1]]):
        kept.append(blind_block)
    if not kept:
        return

    # SAY WHAT WAS DROPPED, and keep it OUT of the recorded keys -- it describes
    # an omission rather than advising a target, so recording it would spend a
    # dedup slot on nothing.
    blocks = [text for _key, text in kept]
    dropped = len(pending) - sum(1 for key, _text in kept if key != _BLIND_KEY)
    if dropped > 0:
        blocks.append(_omission_line(dropped))

    # RECORD ONLY ON A DELIVERED EMIT. print_json_bounded returns whether it fit
    # WITHOUT trimming, and hook_output is explicit that a caller needing the
    # guarantee must check it. This caller needs it: an unchecked trim plus an
    # unconditional record is exactly the permanent per-key silence above. The
    # selection loop should already make a trim impossible -- so if it ever
    # happens, recording nothing means the next command re-advises rather than
    # the keys being spent on text nobody read.
    delivered = print_json_bounded(
        _envelope("\n\n".join(blocks)),
        text_keys=("hookSpecificOutput.additionalContext",),
    )
    if delivered:
        _record(sid, [key for key, _text in kept])


def main() -> int:
    # Advisory: fail OPEN, always exit 0. Never run_guard (that is fail-CLOSED,
    # for irreversible guards only, and its own docstring forbids advisory use).
    #
    # FAIL OPEN, BUT LOUDLY. A bare suppress made a crash indistinguishable from
    # "no gh listing here" -- which is the silence this whole hook exists to
    # break, reproduced in the hook's own error path. The exception goes to
    # stderr, which a PreToolUse hook that exits 0 does NOT show the model, so it
    # costs the session nothing and still lands in the harness log where a human
    # debugging a quiet hook will find it.
    try:
        _process(read_payload())
    except Exception as exc:  # noqa: BLE001 -- advisory: never block on our own bug
        print(
            f"capped_read_advisory: suppressed {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
