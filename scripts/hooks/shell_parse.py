#!/usr/bin/env python3
"""Shared shell-command analysis for guard hooks.

A security guard must classify what a Bash command ACTUALLY executes — its real
subcommands and flags — not what a substring or a naive regex suggests. The
naive approaches fail on, e.g.:

* a commit message that merely *mentions* ``git push`` (must NOT match),
* a quoted flag ``git commit '--no-verify'`` that the shell still passes (MUST
  match),
* a wrapper prefix ``sudo git push`` / ``env X=1 git push`` / ``/usr/bin/git
  push`` (MUST match),
* a nested script ``bash -c 'git commit -n …'`` (the inner command MUST be
  seen),
* a leading redirect ``git 2>/dev/null push`` / ``git 2>&1 commit`` whose
  operator must NOT be mistaken for the subcommand (the push/commit gates MUST
  still match — a leaking redirect once let these slip),
* an approval comment ``# review-override`` that belongs to ONE command segment
  and must not authorize the next.

This module centralizes that parsing so ``git_push_guard``,
``review_enforcement_commit``, and the destructive/path guards agree. Stdlib
only; fail-open (a segment that won't tokenize degrades to a naive split rather
than raising) — a guard must never crash the tool.

That fail-open degradation is SILENT by design, which means ``analyze()`` can
never report its own blind spot: "no gated segment found" and "no gated command
present" are indistinguishable in its return value. A caller that treats the
former as the latter fails OPEN. ``untokenizable()`` exists so a
security-critical caller can tell them apart and choose its own fail direction
at its own boundary — the parser degrades gracefully, each gate decides for
itself what an unverifiable command means. Callers must probe the RAW command:
normalizing text before a blind-spot probe can only ever delete the evidence
the probe looks for.

There is a SECOND blind spot, and it does not look like one, which is why it
needed its own rule. ``untokenizable`` answers "did the parse fail". It cannot
answer "did the parse succeed at the wrong thing" — and shlex, which implements
no shell expansion at all, resolves a word that carries one into a token bash
would never run. When such a word sits in VERB POSITION, the module returns a
clean parse naming an operation nobody asked for, and every gate searching for a
real operation finds none. :func:`_verb_unresolved` marks those segments, and
:func:`analyze_checked` reports the half of them whose cost was measured and
found affordable, so a verb the parser cannot ESTABLISH is treated as
unestablished rather than as absent. The other half, and the number that decided
it, are written out beside :data:`_BLIND_UNRESOLVED_VERB`.
"""

from __future__ import annotations

import enum
import re
import shlex
from bisect import bisect_left as _bisect_left
from bisect import bisect_right as _bisect_right
from dataclasses import dataclass, field, replace
from typing import NamedTuple

# Leading wrappers whose trailing arguments are the real command to inspect.
# Per wrapper: (option flags that consume a following value token, count of bare
# positional args that precede the command). Lets `timeout 5 git push`,
# `sudo -u root git push`, `nice -n 10 git push` resolve to the real executable.
_WRAPPER_SPEC = {
    "sudo": (
        {
            "-u",
            "-g",
            "-p",
            "-C",
            "-U",
            "-R",
            "-h",
            "-t",
            "-D",
            "-r",
            "-T",
            "--user",
            "--group",
            "--prompt",
            "--chdir",
            "--close-from",
            "--role",
            "--type",
            "--host",
            "--other-user",
            "--command-timeout",
            "--chroot",
        },
        0,
    ),
    "doas": ({"-u", "-C"}, 0),
    # env's split-string carrier needs GNU argv decoding, not a value flag.
    # _env_command handles its options before the generic wrapper walk.
    "env": ({"-u", "--unset", "-C", "--chdir"}, 0),
    "nice": ({"-n", "--adjustment"}, 0),
    "ionice": ({"-c", "--class", "-n", "--classdata", "-p", "--pid"}, 0),
    "chrt": (set(), 1),
    "timeout": ({"-s", "--signal", "-k", "--kill-after"}, 1),
    "stdbuf": ({"-i", "-o", "-e", "--input", "--output", "--error"}, 0),
    "nohup": (set(), 0),
    "setsid": (set(), 0),
    "time": ({"-o", "--output", "-f", "--format"}, 0),
    "command": (set(), 0),
    # `builtin` runs its argument as a shell builtin, so `builtin eval '…'` and
    # `builtin source f` reach the eval/source builtins WITH their inline-string
    # /file payloads. Strip it transparently (like `command`) so the wrapped
    # carrier is revealed and the carrier arm catches it — rather than listing
    # `builtin` itself as a carrier, which would over-block `builtin cd`.
    "builtin": (set(), 0),
    # uutils' multicall binary, the default on Ubuntu 26.04: `coreutils <tool> ...`
    # runs the tool. GNU's own multicall form, `--coreutils-prog=<tool>`, is not
    # modelled: no Ubuntu or Debian package ships that build (read, not measured).
    "coreutils": (set(), 0),
    "exec": ({"-a"}, 0),
    # `-e/--eof` and `-i/--replace` are NOT here, and their absence is the point.
    # xargs gives them OPTIONAL values (`--eof[=END]`, `--replace[=R]`), so as a
    # bare token they consume nothing — and listing them made this walk eat the
    # command word instead. MEASURED: `xargs -i <cmd>` and `xargs -e <cmd>` both
    # RUN <cmd>, while the parser resolved past it and the push guard exited 0 on
    # a command it blocks when written plainly. This is the same failure
    # `--isolated` taught the uv table: a wrongly-listed flag is the dangerous
    # direction of a list like this, because it mis-parses a form that works
    # rather than one that does not. `-E` and `-I` keep REQUIRED separate values
    # (`-E END`, `-I R`) and stay.
    "xargs": (
        {
            "-I",
            "-n",
            "--max-args",
            "-P",
            "--max-procs",
            "-s",
            "--max-chars",
            "-E",
            "-L",
            "--max-lines",
            "-d",
            "--delimiter",
            "-a",
            "--arg-file",
            "--process-slot-var",
        },
        0,
    ),
    # Tool-runner front-ends that take the wrapped command directly, with no
    # subcommand between: `uvx pytest …`, `xvfb-run pytest …`.
    "uvx": ({"--from", "--with", "--python", "-p", "--index", "--constraints"}, 0),
    # Derived from the INSTALLED script's own `getopt` spec (`+ae:f:hn:lp:s:w:`)
    # plus its case block, not from `--help` prose: an earlier reading of the help
    # output picked `--server-num` out of a WRAPPED DESCRIPTION line and produced a
    # false entry. `a`, `h` and `l` take no value; every other short option does,
    # and each has a long spelling that was missing here. A missing entry is the
    # fail-open direction for a wrapper — the option's VALUE resolves as the exe,
    # so a guard keyed on the real command never fires.
    "xvfb-run": (
        {
            "-n",
            "--server-num",
            "-s",
            "--server-args",
            "-f",
            "--auth-file",
            "-e",
            "--error-file",
            "-p",
            "--xauth-protocol",
            "-w",
            "--wait",
        },
        0,
    ),
}
_WRAPPERS = set(_WRAPPER_SPEC)
# Package managers / task runners that carry a real command after a literal
# `run` subcommand: `uv run pytest …`, `poetry run pytest …`.
#
# Gated on the subcommand LITERAL rather than modelled as a positional-consuming
# _WRAPPER_SPEC entry, and that distinction is load-bearing for safety. A blanket
# `("uv", (set(), 1))` would consume the first bare word of EVERY uv subcommand,
# so `uv rm -rf /` would eat `rm` and resolve the exe past it — HIDING a command
# the destructive gate catches today. Revealing a wrapped command is the
# monotonic-safe direction this resolver promises; skipping past one is not.
# A front-end invoked with any other subcommand (`uv pip install …`) is therefore
# left resolving to the front-end itself, exactly as before.
_RUN_CARRIERS = frozenset({"uv", "poetry", "hatch", "pdm", "pipenv", "rye"})
#: Carriers this set deliberately LACKS — test_carrier_sets fails when a union
#: member is absent without a recorded reason (#2232).
_RUN_CARRIER_EXCLUDES: dict[str, str] = {
    "uvx": "no `run` subcommand to gate on — uvx execs the tool directly; an "
    "unstripped uvx segment is handled by the recoverable branch in "
    "_strip_wrappers, not the run gate",
    **{name: "not a package-manager `run` front-end — gating it on a `run` "
        "literal here would swallow the first bare word of every subcommand"
        for name in (
            "eval", "su", "runuser", "setpriv", "chroot", "flock", "watch",
            "script", "systemd-run", "unshare", "nsenter", "pkexec", "runcon",
            "sg", "ssh", "find", "parallel", "docker",
            "xargs", "bash", "sh", "dash", "zsh", "ksh", "ash",
        )},
}
#: Launchers that RUN another command and whose grammar this resolver refuses to
#: model. They are deliberately NOT `_WRAPPER_SPEC` entries: the walk already
#: stops at an unknown wrapper and leaves the segment on the launcher, so this
#: set does not change parsing at all. It NAMES that state for consumers.
#:
#: WHY NOT A TABLE. `runuser --help` documents TWO grammars selected by flag —
#: `-u user [--] command` (argv) and the su-compatible `-c 'string'` (a string
#: the shell re-parses) — so one arity entry cannot be right for both, and being
#: wrong on the `-c` form is FAIL-OPEN. `eval` has no grammar to table at all: it
#: re-parses whatever string it is handed. The `sudo -S` note in `_WRAPPER_SPEC`
#: refuses the same treadmill for the same reason, and a wrong arity CONSUMES THE
#: COMMAND WORD — a bypass reached by trying to be more precise.
#:
#: ⚠ NAMING A CARRIER CLOSES NOTHING BY ITSELF. An un-stripped segment is simply
#: a hidden command (see `_strip_wrappers`, where `recoverable` is true for
#: `uvx` alone). The hole closes only where a CONSUMER keys a conservative
#: fallback on this set — `full_suite_guard._CARRIER_EXES` and
#: `worktree_cwd_guard._CARRIER_NAMES` are the two shipped precedents.
#:
#: MEASURED on the deployed parser, with controls: every name below reports only
#: the launcher, while `sudo`, `command` and a bare `rm` resolve correctly.
#:
#: MEMBERSHIP IS A FLOOR, NOT A SURVEY OF THE CLASS — an earlier revision of
#: this comment claimed it was enumerated. A consumer refuses on the carrier
#: itself and never reads what it carries, so membership decides a refusal
#: outright, and the true class is "any command that re-parses or dispatches a
#: string it was handed" — open-ended, since it also includes `xargs`, `awk`,
#: any language's `-c`/`eval` flag, and a shell FUNCTION defined earlier in the
#: same command. What is enumerated is the subset that SELF-RESOLVES on THIS
#: parser (`seg.exe` literally equals the launcher name). The count is stated
#: here because a comment naming a different number than the set below is how an
#: omission stops looking like one — FOURTEEN as of this revision. (`source`,
#: `.` and `builtin` were briefly members and were removed: they run a FILE or a
#: builtin, not an inline string, so a removal cannot hide in the command text.
#: See the note beside the set.)
#:
#: COST IS NOT ZERO, and an earlier revision of this comment said it was. Each
#: consumer's rate is its own, because their prefilters differ and no rate
#: transfers between them.
#:
#: protected_paths: MEASURED end-to-end (real guard as a subprocess, each corpus
#: row's own cwd) over 83,201 recorded commands — 19 refusals (0.023%), 0
#: relaxed, every one recoverable by re-issuing without the launcher. This is
#: AFTER per-segment scoping; dropping the file-runners source/./builtin from the
#: carrier set leaves it unchanged — source contributes 0 to its per-segment arm
#: (MEASURED, 3 firings with and without). Also recorded at the branch that
#: produces it, in protected_paths_guard.py.
#:
#: destructive: MEASURED end-to-end (real guard as a subprocess) against
#: origin/main — 78 refusals of 83,201 recorded commands (0.094%), 0 relaxed. Of
#: the 78, ~53 are the unreadable-blind branch (heredoc BODIES the parser cannot
#: read, #1748) and ~25 are genuine hidden carriers (literal, variable-indirected
#: or opaque-payload). An intermediate revision reached 297 here, 219 of them
#: `source ~/.venv/bin/activate && rm …` (venv activation, which CLAUDE.md
#: mandates) — per-segment scoping the resolved carrier arm and dropping the
#: file-runner carriers eliminated all 219; the opaque-payload re-close (so a
#: variable-indirected removal in a carrier cannot walk past the literal check)
#: added ~8 conservative refusals back.
#:
#: git_push: 0 of 83,201 (0.000%). Its carrier arm is per-segment and its
#: baseline (origin/main) has no carrier arm at all; the arm fires on no recorded
#: command, so a carried gated op converges with the existing raw-text net.
#:
#: Each guard needs its OWN bounded run — the combined three-guard subprocess
#: sweep did not finish inside an hour. Quote the end-to-end number; an earlier
#: 17/99/22 was wrong precisely because a figure outlived the mechanism it was
#: measured against.
#:
#: ⚠ THE 17/99/22 THAT ONCE STOOD HERE WERE WRONG IN TWO WAYS. The 99 and the 22
#: were measured against mechanisms that no longer ship (a name-list
#: command-position test; a carrier scope read over the whole command rather than
#: the carrier's own segment). The 17 was a METHOD error: it came from importing
#: the guard's predicate and calling it directly, which passes no `cwd` — the
#: real guard reads one — and end-to-end the figure was 21, since narrowed to 19
#: by per-segment scoping. Quote the end-to-end number; a reproduction of a guard
#: measures the reproduction until the guard itself is run.
#:
#: ⚠ `ssh` IS DELIBERATELY ABSENT, and it is the one a reviewer will ask about.
#: It does not belong here: `ssh host "…"` runs the command on ANOTHER MACHINE,
#: so checking it against THIS box's protected paths is a category error.
#: MEASURED over 81,877 recorded commands, `ssh` alone would newly refuse 214 —
#: every sampled one a file copy or a remote probe that publishes and deletes
#: nothing locally, i.e. an order of magnitude above the whole set's cost, for
#: commands whose effects are not on this machine at all. Gating a remote
#: command needs its own design; it is tracked separately rather than solved by
#: appending a name to this set.
#: Carriers this set deliberately LACKS — test_carrier_sets fails when a union
#: member is absent without a recorded reason (#2232). The `ssh` reasoning is
#: the long comment above; the rest:
#:
#: - package front-ends gate on a `run` literal (_RUN_CARRIERS), not free
#:   re-parse — modelling them here would consume the first bare word of
#:   every subcommand, the bypass `_RUN_CARRIERS` exists to avoid;
#: - `find`/`parallel`/`xargs` carry visible argv, not an opaque string —
#:   `xargs` is a `_WRAPPER_SPEC` entry the resolver strips through, and a
#:   `find -exec` payload is opened as a segment of its own by
#:   `_launcher_payloads` (#2997). Before that, a token scan saw the bare `rm`
#:   but no segment-keyed guard saw a carried `git push`: MEASURED, the push
#:   gate gave `find … -exec git push \;` no decision at all;
#: - `docker` is the same remote-class reasoning as `ssh`: the command runs
#:   inside a container, not on this box's filesystem;
#: - the nested shells are `_NESTED_SHELLS`, modelled by the resolver's own
#:   recursion rather than named as carriers.
_REPARSE_CARRIER_EXCLUDES: dict[str, str] = {
    **{name: "a `run`-gated package front-end, not a free re-parse — see "
        "_RUN_CARRIERS"
        for name in ("uv", "uvx", "poetry", "hatch", "pdm", "pipenv", "rye")},
    "ssh": "runs the command on ANOTHER machine — remote gating is its own "
    "design, tracked separately (#2231); see the comment above",
    "docker": "runs the command inside a container — same remote-class "
    "reasoning as ssh",
    "find": "carries visible argv (`find -exec rm …`), not an opaque string — "
    "`_launcher_payloads` opens it as a segment of its own (#2997)",
    "parallel": "carries visible argv, not an opaque string; its grammar is "
    "not modelled yet (tracked on #4561)",
    "xargs": "a `_WRAPPER_SPEC` entry — the resolver already strips through "
    "it, so it never reaches the carrier state",
    **{name: "a nested shell — modelled by the resolver's own recursion "
        "(_NESTED_SHELLS), not a carrier to refuse on"
        for name in ("bash", "sh", "dash", "zsh", "ksh", "ash")},
}
_REPARSE_CARRIERS = frozenset(
    {
        "eval",
        "su",
        "runuser",
        "setpriv",
        "chroot",
        # Self-resolving on the deployed parser, same class as the five above.
        "flock",
        "watch",
        "script",
        "systemd-run",
        "unshare",
        "nsenter",
        "pkexec",
        "runcon",
        "sg",
    }
)
# `source`/`.` are NOT carriers, though an earlier revision of this branch added
# them: they run the contents of a FILE, not an inline command STRING, so a
# removal cannot be HIDDEN in the command text the way `eval "rm …"` or
# `sh -c "rm …"` hides it. The visible `rm` in `source x && rm …` is a separate,
# resolvable segment the ordinary scan already grades, and every consumer of this
# set scopes PER SEGMENT, so the `source` segment never triggers a refusal.
# Treating them as opaque carriers refused every `source ~/.venv/bin/activate &&
# rm …` — MEASURED 219 of 83,201 recorded commands, almost all venv activation,
# which CLAUDE.md itself mandates. Same threat model as `ssh`/`bash script.sh`.
#
# `builtin` is NOT dropped the same way, and an earlier version of this note was
# wrong to lump it in: `eval` and `source` ARE shell builtins, so
# `builtin eval 'rm …'` DOES reach an inline string. It is handled as a
# TRANSPARENT PREFIX in `_WRAPPER_SPEC` (like `command`) — the resolver strips it
# and the revealed `eval` (caught) or `source`/`.` (file-runner) is classified.
# Value-consuming flags accepted BEFORE the wrapped command, on either the
# front-end or its `run` subcommand.
#
# STILL non-exhaustive — but the claim that used to sit here, that an unlisted
# `--flag value` "can only ADD a gate hit, never remove one", was FALSE and is
# withdrawn. It holds only for a flag AFTER `run`. Before it, the flag's value
# becomes the first bare word, `run` is never matched as the subcommand, and the
# carrier stays OPAQUE — a fail-OPEN miss. MEASURED through the real
# `full_suite_guard`: `uv --color always run pytest` and
# `uv --cache-dir /tmp/c run pytest` both exited 0 (allowed) where `uv run pytest`
# exits 2 (blocked).
#
# Enumerating uv's option grammar is not the fix — that is an open set, and each
# missing entry is the next round's finding (this list reached four). The
# residual is closed at the CALLER instead: `full_suite_guard` treats an
# unresolved run-carrier as unresolved rather than allowed. This list only has to
# keep the COMMON forms resolving so that fail-closed leg stays rare.
#
# `--isolated` was removed: it is BOOLEAN in `uv run`, so listing it here made
# the parser eat the command word. MEASURED: `uv run --isolated pytest` resolved
# its exe to `tests/` and the guard allowed it. A wrongly-listed flag is the more
# dangerous direction of this list, because it mis-parses a COMMON form rather
# than an exotic one.
_RUN_CARRIER_VALUE_FLAGS = frozenset(
    {
        "--with",
        "--with-requirements",
        "--python",
        "-p",
        "--directory",
        "-C",
        "--project",
        "--extra",
        "--group",
        "--index",
        "--env-file",
    }
)
# Interpreters that run a script string passed after -c; recurse into it.
_NESTED = {"bash", "sh", "dash", "zsh", "ksh", "ash"}
# Shell tokens that can front a SIMPLE COMMAND within a segment (after
# split_segments has already cut on ; | & && || newline). Stripping them at
# command position lets analyze() resolve the real exe THROUGH a control
# structure or group — `if …; then git clean -f; fi`, `while …; do …`,
# `! git clean`, `{ git clean -f; }` — so a gate that keys on `seg.exe == git`
# is not silently skipped. EXCLUDES `for/case/select/in` (they front a WORD, not
# a command: `for x in a b`) and all block CLOSERS (`fi done esac } )` — never
# precede a command). Group opener `(` (bare and GLUED, `(git`) is handled
# structurally in _strip_wrappers, not via this set.
_CMD_POSITION_WORDS = frozenset({"!", "if", "elif", "while", "until", "then", "do", "else", "{"})
# git global options that consume the FOLLOWING token as their value.
#
# MEASURED against the installed binary, NOT read from `git -h` — that usage
# line omits `--attr-source` entirely while git accepts it and runs the
# subcommand after it. A missing member is the FAIL-OPEN direction here: the
# walks below skip an unlisted `-`-prefixed token alone, so the option's VALUE
# lands in the verb slot and the real subcommand is never reached.
#
# `--super-prefix` is retained although git 2.43 rejects it — the set is
# version-dependent, and an entry for an option a given git lacks is inert
# because that git refuses the command outright.
#
# Four copies of this set exist (here, git_push_guard, review_enforcement_commit,
# pre_push_privacy_review) and are locked identical by
# tests/test_hooks/test_value_flag_consistency.py. Update all of them together.
_GIT_OPTS_WITH_ARG = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--config-env",
    "--attr-source",
    "--shallow-file",
}
# The other two halves of git's global-option world, so the walks below can tell
# an option they KNOW is harmless from one they have simply never heard of.
#
# Both MEASURED against the installed binary with an oracle: for every candidate
# the strings table yields, run it in front of a subcommand whose output only
# the SUBCOMMAND can produce, and see whether that marker appears. Of 750
# candidates: 8 consumers, 12 valueless, 4 that run no subcommand, 726 that git
# rejects outright.
#
# THE ORACLE MUST NOT RESOLVE THROUGH THE REPOSITORY, and the first version of
# it did. Reading the marker from the probe repo's own config makes the lookup
# MISS for any global that changes repository or config resolution — the
# subcommand ran, the marker is simply not where the probe looked — and that
# scores the option as "git rejects it outright". `--bare` is exactly that
# case: a plain valueless global, advertised in git's own usage line, scored as
# rejected and left out of every set. The marker now lives in a file named by
# absolute path (`config --file <abs> --get`), which no global redirects.
# Found by adversarial review; the first sweep's counts were wrong by two.
#
# VALUELESS: git accepts it, consumes nothing, and the subcommand still runs. The
# walk steps over the option alone.
_GIT_OPTS_VALUELESS = frozenset(
    {
        "-P",
        "-p",
        "--bare",
        "--paginate",
        "--no-pager",
        # MEASURED on git 2.55.0 (compiled from source, marker oracle): both
        # run the subcommand and consume nothing. git 2.43 REJECTS both
        # outright, so on an older git these entries are inert — that git
        # refuses the command before any walk matters — which is why the local
        # sweep against 2.43 could not find them and CI's newer git could:
        # its usage-line completeness test went RED naming exactly these two.
        # Raised by review before CI confirmed it.
        "--no-lazy-fetch",
        "--no-advice",
        "--no-optional-locks",
        "--no-replace-objects",
        "--literal-pathspecs",
        "--no-literal-pathspecs",
        "--glob-pathspecs",
        "--noglob-pathspecs",
        "--icase-pathspecs",
    }
)
# NO SUBCOMMAND: git handles the option itself and the subcommand never runs, so
# there is no operation for a gate to miss. `--exec-path`, `--html-path`,
# `--man-path` and `--info-path` print and exit 0. The other three are here for a
# DIFFERENT measured reason and the difference is why they are not called
# "terminal": `git --version config --get x` exits 129 with "unknown option
# `get'" — git substitutes its own `version`/help operation and hands the rest to
# THAT, so the real subcommand is equally unreachable while the exit status is a
# failure rather than a clean print. Either way nothing gated runs, which is the
# only property this set asserts.
#
# They need entries even though git rejects the command, because under the closed
# world below an unlisted option is refused — and `--version`/`--help`/`-h` are
# 17 of the 117 unknown-option occurrences in the command corpus. Without them
# the commonest benign global on the box starts blocking. `-v` is here for the
# same reason and behaves identically; it was missed by the first sweep.
# ATTACHED-ONLY no-subcommand globals: `--list-cmds=<groups>` exits 0, prints the
# command list, and does NOT run the subcommand — but the BARE spelling is
# REJECTED (rc=129, "unknown option"). The exact mirror of `--exec-path`, which
# is terminal bare and RUNS the subcommand when attached, so the two cannot
# share one set.
#
# Absent from `git -h`, so the usage-line completeness test cannot see it — it
# was found by review, not by the sweep. Not hypothetical: the installed
# bash-completion script calls
# `__git --list-cmds=main,others,alias,nohelpers`, so refusing it would refuse a
# spelling the shell environment itself uses.
_GIT_OPTS_NO_SUBCOMMAND_ATTACHED = frozenset({"--list-cmds"})
_GIT_OPTS_NO_SUBCOMMAND = frozenset(
    {
        "--exec-path",
        "--html-path",
        "--man-path",
        "--info-path",
        "--version",
        "--help",
        "-h",
        "-v",
    }
)
# git-commit short flags that consume the REST of their short-bundle as a value
# (so -minitial is `-m initial`, not a bundle containing -n).
_COMMIT_ARG_FLAGS = "mFCc"


@dataclass
class Segment:
    """One executed command segment."""

    exe: str  # resolved executable's usual name (e.g. "git", "gh"), "" if unknown
    argv: list[str]  # argv with wrappers/env-assignments stripped
    override: bool  # a trailing `# review-override` shell comment on this segment
    raw: str  # the raw segment text (for messages)
    depth: int = 0  # 0 = top level, >0 = inside a sh -c script
    redirects: list[str] = field(
        default_factory=list
    )  # expansion redirect targets excised from argv
    #: The words choosing WHICH operation this segment runs carry a shell
    #: expansion, so ``exe``/``argv`` name something other than what bash runs.
    #: See :func:`_verb_unresolved`. A guard must not read a False verdict off
    #: this segment's verb; :func:`analyze_checked` reports it as a blind spot.
    verb_unresolved: bool = False
    #: The program this segment runs when its ``$"..."`` locale quoting is read as
    #: plain double quotes, where that differs from ``exe``. A CANDIDATE, never the
    #: executable: the shell may translate such a word before it runs. See
    #: :func:`_locale_reading`.
    locale_program: str = ""
    #: The script this segment's shell runs when its ``$"..."`` locale quoting is
    #: read as plain double quotes, where that differs from the script the parse
    #: found (``sh -c $"git push"``, ``bash $"-c" '...'``). A CANDIDATE, never
    #: parsed into segments of its own; see :func:`locale_candidates`.
    locale_script: str = ""
    #: The launcher this segment was read out of (``find``, ``flock``,
    #: ``git rebase --exec``, ...), "" for a segment the shell runs itself. See
    #: :func:`_launcher_payloads`. A guard that must not judge a carried command
    #: as if it were typed (it may run in another directory) reads this.
    carried_by: str = ""
    #: The payloads this launcher segment carried that the parse did NOT open (too
    #: many, over budget, too deep, unreadable, or an untokenizable segment, whose
    #: whole text stands in). The push guard refuses when one names git or gh, so
    #: a dropped payload is never a way past it (#2997). Set on the segment view
    #: only: a policy row is recorded before its payloads are read.
    dropped: tuple[str, ...] = ()


@dataclass
class PolicySegment(Segment):
    """Opt-in facts from the same scan; never added to the historical view."""

    position: tuple[int, ...] = ()
    targets: tuple[tuple[str, str | None], ...] = ()
    contexts: tuple[tuple[str, str | None], ...] = ()
    ancestors: tuple[tuple[str, str | None], ...] = ()
    scope_kind: str = "root"


def _redirect_operator_len(command: str, i: int) -> int | None:
    """Length of a shell REDIRECT operator starting at ``command[i]``, else None.

    The closed bash redirect grammar (operator only — a leading fd digit is
    already buffered and the following target is consumed by the caller):
    ``>`` ``>>`` ``>&`` ``>|`` ``<`` ``<<`` ``<<<`` ``<&`` ``&>`` ``&>>``.
    A bare ``&`` (background) and a bare ``|`` (pipe) are NOT redirects — they
    stay control operators. Process substitution ``>(…)``/``<(…)`` is
    deliberately NOT treated as a redirect (see ``_substitutions``' documented
    gap); ``>(`` returns length 1 here so the ``(`` is handled normally.
    """
    n = len(command)
    c = command[i]
    if c == "&":  # &> / &>> only — a lone '&' is the background control operator
        if i + 1 < n and command[i + 1] == ">":
            return 3 if (i + 2 < n and command[i + 2] == ">") else 2
        return None
    if c == ">":
        nxt = command[i + 1] if i + 1 < n else ""
        return 2 if nxt in (">", "&", "|") else 1
    if c == "<":
        if command[i + 1 : i + 3] == "<<":  # <<<
            return 3
        nxt = command[i + 1] if i + 1 < n else ""
        return 2 if nxt in ("<", "&") else 1
    return None


# The word scanner lives in shell_words.py, shared with the secret scrubber, and is
# loaded by path beside this file: a bare import would take whatever module of that
# name comes first on sys.path, which in a process with two checkouts can be the
# other one. A failure here propagates to each guard's degraded import wrapper.
def _load_shell_words():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "_shell_parse_words", Path(__file__).with_name("shell_words.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_shell_words = _load_shell_words()
_TARGET_STOP = _shell_words._TARGET_STOP
_command_sub_end = _shell_words._command_sub_end
_redirect_target_end = _shell_words._redirect_target_end
_word_left_open = _shell_words._word_left_open


class _ParsedSegment(NamedTuple):
    """A split segment with two text views.

    ``raw`` is byte-identical to what ``split_segments`` has always returned (the
    executed-segment string, comment retained; an EXPANSION-carrying redirect target
    is retained so ``_substitutions`` still sees the nested command it EXECUTES).
    ``argv_src`` is ``raw`` with every redirect operator+target removed — the string
    ``analyze`` tokenizes into argv, so a redirect target can never spoof the
    subcommand. ``redirects`` are the expansion operator-target words excised from
    ``argv_src`` (observability).
    """

    raw: str
    argv_src: str
    redirects: tuple[str, ...]


_PLAIN_DATA_HEREDOC_LINE = re.compile(
    r"^(?P<receiver>[^$`\\(){}#|;&<>]*?)"
    r"<<'(?P<word>[A-Za-z_][A-Za-z0-9_]*)'(?P<tail>.*)$"
)
_IDIOM_DATA_HEREDOC_LINE = re.compile(
    r"""^(?P<receiver>[^$`\\(){}#|;&<>]*?)"""
    r"""(?P<flag>--message|-m|--body|-b)(?P<separator>[ \t]+|=)"""
    r""""\$\((?:cat) <<'(?P<word>[A-Za-z_][A-Za-z0-9_]*)'$"""
)


def _data_heredoc_tail_is_allowed(tail: str) -> bool:
    i = 0
    while i < len(tail):
        while i < len(tail) and tail[i] in " \t":
            i += 1
        if i == len(tail):
            return True
        if tail.startswith(">", i):
            i += 1
        elif i + 1 < len(tail) and tail[i] in "12" and tail[i + 1] == ">":
            i += 2
        else:
            return False
        while i < len(tail) and tail[i] in " \t":
            i += 1
        if not tail.startswith("/dev/null", i):
            return False
        i += len("/dev/null")
        # The word ends only at whitespace or another `>`: bash reads a glued
        # digit (`>/dev/null2>/dev/null`) as part of the file name.
        if i < len(tail) and tail[i] not in " \t>":
            return False
    return True


def _has_data_file_flag(argv: list[str], flags: frozenset[str]) -> bool:
    for i in range(2, len(argv)):
        if argv[i] in flags and i + 1 < len(argv) and argv[i + 1] == "-":
            return True
        if any(argv[i] == f"{flag}=-" for flag in flags if flag.startswith("--")):
            return True
    return False


def _data_heredoc_receiver_is_allowed(
    argv: list[str], *, idiom_flag: str | None = None
) -> bool:
    if not argv or "/" in argv[0] or "=" in argv[0]:
        return False

    if argv[0] == "cat":
        return idiom_flag is None and argv in (["cat"], ["cat", "-"])

    if argv[0] == "git" and len(argv) > 1:
        if argv[1] in {"commit", "tag"}:
            subcommand_args_start = 2
        elif (
            argv[1] == "notes"
            and len(argv) > 2
            and argv[2] in {"add", "append"}
        ):
            subcommand_args_start = 3
        else:
            return False
        if idiom_flag is not None:
            return idiom_flag in {"-m", "--message"}
        return _has_data_file_flag(
            ["git", argv[1], *argv[subcommand_args_start:]], frozenset({"-F", "--file"})
        )

    if (
        argv[0] == "gh"
        and len(argv) > 2
        and argv[1] in {"pr", "issue"}
        and argv[2] in {"create", "comment", "edit"}
    ):
        if idiom_flag is not None:
            return idiom_flag in {"-b", "--body"}
        return _has_data_file_flag(
            ["gh", argv[1], *argv[2:]], frozenset({"-F", "--body-file"})
        )

    return False


def excise_data_heredoc(command: str) -> tuple[str, str] | None:
    """Return the command with one proven data-heredoc body removed, and that body.

    This narrow grammar cannot see whether ``cat``, ``git`` or ``gh`` was redefined
    outside the command (through ``PATH`` or earlier session state).
    """
    if len(command) > MAX_COMMAND_CHARS:
        return None
    newline = command.find("\n")
    if newline < 0:
        return None

    first_line = command[:newline]
    plain = _PLAIN_DATA_HEREDOC_LINE.match(first_line)
    idiom = None
    if plain is not None:
        receiver_text = plain.group("receiver")
        if not receiver_text or receiver_text[-1] not in " \t":
            plain = None
        else:
            receiver_text = receiver_text.rstrip(" \t")
            tail = plain.group("tail")
            try:
                argv = shlex.split(receiver_text)
            except ValueError:
                plain = None
            else:
                if not _data_heredoc_receiver_is_allowed(argv) or not (
                    _data_heredoc_tail_is_allowed(tail)
                ):
                    plain = None

    if plain is not None:
        word = plain.group("word")
    else:
        idiom = _IDIOM_DATA_HEREDOC_LINE.match(first_line)
        if idiom is None:
            return None
        separator = idiom.group("separator")
        body_argument = (
            f"{idiom.group('flag')}={_DATA_HEREDOC_BODY_PLACEHOLDER}"
            if separator == "="
            else f"{idiom.group('flag')}{separator}{_DATA_HEREDOC_BODY_PLACEHOLDER}"
        )
        try:
            argv = shlex.split(idiom.group("receiver") + body_argument)
        except ValueError:
            return None
        if not _data_heredoc_receiver_is_allowed(
            argv, idiom_flag=idiom.group("flag")
        ):
            return None
        word = idiom.group("word")

    body_start = newline + 1
    line_start = body_start
    while line_start <= len(command):
        line_end = command.find("\n", line_start)
        if line_end < 0:
            line_end = len(command)
        line = command[line_start:line_end]
        if line == word:
            after_start = line_end + 1 if line_end < len(command) else len(command)
            after = command[after_start:]
            if idiom is not None and not after.startswith(')"'):
                return None
            # Only one body is excised, so a later heredoc's body would be read
            # as commands where main strips or parses it its own way: leave the
            # whole command to main's path.
            if "<<" in after:
                return None
            return command[: newline + 1] + after, command[body_start:line_start]
        if line.lstrip().startswith(word) or line_end == len(command):
            return None
        line_start = line_end + 1
    return None


_DATA_HEREDOC_BODY_PLACEHOLDER = "__DATA_HEREDOC_BODY__"


def _excised_text(command: str) -> str:
    excised = excise_data_heredoc(command)
    return excised[0] if excised is not None else command


#: Characters after which an unquoted ``#`` starts a word, so bash reads a
#: comment at the top level (MEASURED with bash 5: after whitespace, ``;``, ``|``,
#: ``&&``, ``<`` and ``>``; not mid-word, not after ``{``, ``$`` or an escaped
#: space). After ``<`` or ``>`` the redirect scan runs first and takes the ``#``
#: as its target, so ``>#f`` keeps the old reading (bash errors; nothing runs). ``(`` and ``)`` are left out on purpose: with ``extglob`` on, ``+(a)#b``
#: and ``@(#x)`` are one pattern word whose ``#`` is literal, and a hook cannot know
#: a script turned it on. Inside ``${…}`` or a backtick the same ``#`` is NOT a
#: comment (``${x:- #}``); ``_TopLevel`` skips only where nothing is open.
_COMMENT_AFTER = frozenset(" \t\n;&|<>")


def _starts_comment(command: str, i: int) -> bool:
    """Whether the unquoted ``#`` at ``i`` opens a bash comment.

    It must start a word: at the start of the command, or after a character in
    ``_COMMENT_AFTER`` that is not itself backslash-escaped (``echo \\ #x`` passes
    `` #x`` as an argument, and bash runs what follows on the line).
    """
    if i == 0:
        return True
    if command[i - 1] not in _COMMENT_AFTER:
        return False
    k = i - 1
    while k > 0 and command[k - 1] == "\\":
        k -= 1
    return (i - 1 - k) % 2 == 0


class _TopLevel:
    """Is an offset of ``command`` at bash's top level: outside every quote and
    every open ``(``, ``[``, ``{`` and backtick?

    A separate, bash-like pass (quotes, and backslash escapes outside single
    quotes) advanced lazily as the scan moves forward, so the whole parse stays
    linear. Comment skipping asks it before every comment: ``parse_segments``
    tracks none of that nesting, and a ``#`` inside ``${x:- #}`` or a backtick
    is text to bash, so skipping it there hid the next command (an
    adversarial review measured a push guard flip from deny to allow). Openers
    are kept on a stack and each closer must match the top one; a closer that
    matches nothing or the wrong opener (``echo ] ${x:- #}``, a ``case`` pattern's
    ``)``, ``${x:- ) #}``) means this pass no longer knows where bash is, so it
    turns comment skipping off for the rest of the command, sticky. That is
    exactly the scan the parser had before comments were modelled. Counting
    instead of matching let one stray closer cancel a later opener (security
    review, measured: the push was hidden again).
    """

    _CLOSES = {")": "(", "]": "[", "}": "{"}

    def __init__(self, command: str) -> None:
        self.command = command
        self.pos = 0
        self.quote: str | None = None
        self.stack: list[str] = []
        self.lost = False

    def at(self, i: int) -> bool:
        cmd = self.command
        while self.pos < i and not self.lost:
            c = cmd[self.pos]
            if self.quote == "'":
                if c == "'":
                    self.quote = None
            elif self.quote == '"':
                if c == "\\":
                    self.pos += 1
                elif c == '"':
                    self.quote = None
            elif c == "\\":
                self.pos += 1
            elif c in "'\"":
                self.quote = c
            elif c in "([{":
                self.stack.append(c)
            elif c in self._CLOSES:
                if not self.stack or self.stack.pop() != self._CLOSES[c]:
                    self.lost = True
            elif c == "`":
                if self.stack and self.stack[-1] == "`":
                    self.stack.pop()
                else:
                    self.stack.append(c)
            self.pos += 1
        return not self.lost and self.pos == i and self.quote is None and not self.stack

    def skip(self, j: int) -> None:
        """The scan skipped a comment ending at ``j``: bash ignores its text too."""
        self.pos = max(self.pos, j)


def parse_segments(
    command: str,
    *,
    _splits: list[int] | None = None,
    _openers: list[int] | None = None,
    _starts: list[int] | None = None,
    _ranges: list[tuple[int, int, bool]] | None = None,
    _targets: list[tuple[int, str, str | None]] | None = None,
) -> list[_ParsedSegment]:
    """Split a command line into executed segments, returning per segment BOTH the raw
    text and a redirect-STRIPPED argv source (see ``_ParsedSegment``).

    ``_splits`` and ``_openers`` are internal and never change the result. When a list
    is passed, ``_splits`` receives the offset of every newline this parse SPLIT on,
    and ``_openers`` the offset of every ``<<`` (never ``<<<``) this loop reads outside
    quotes (see :func:`_heredoc_hidden_suffixes`). Deliberately EVERY one: a ``<<`` in
    a comment, in arithmetic or in a here-doc body is not an opener to bash, but
    telling those apart means emulating bash, and recording one too many can only add
    a blind spot. ``_starts``, likewise internal, receives per returned segment the
    offset in ``command`` where its ``raw`` would begin if it is a plain slice (the
    caller verifies that; a redirect rewrites ``raw``).

    Quote-aware: an operator inside a quoted string does not split. Splits on ``&&``,
    ``||``, ``;``, ``|``, ``&`` and newlines. A ``#`` comment (opened outside quotes)
    runs to end-of-line and is retained in ``raw`` so override detection can see it.

    Redirect-aware: a redirection (``2>/dev/null``, ``> out.log``, ``2>&1``, ``&>log``,
    ``>| f``, ``< in``, ``<<<here``) is consumed — operator AND target. A PLAIN-filename
    target is dropped from BOTH views. A target that can carry a command expansion (any
    ``$`` or backtick — ``2>$(rm x)``, ``2>"$(rm x)"``, ``2>$VAR``, backtick) is KEPT in
    ``raw`` (so ``_substitutions`` still sees the nested command a substitution redirect
    target EXECUTES) but EXCLUDED from ``argv_src`` — so it can no longer leak into argv
    and spoof ``git_subcommand``/``commit_skips_hooks`` (the push/commit fail-open this
    split closes). Process substitution ``<(…)``/``>(…)`` keeps its ``(body)`` in BOTH views, as a
    word; :func:`_process_substitution_spans` reads the body for the guards.
    ``raw`` stays byte-identical to the historical ``split_segments`` output for every
    ordinary command (the cwd/occurrence consumers match ``Segment.raw`` against a fresh
    re-split; locked by a golden test over a broad corpus). ONE intentional difference
    from the pre-#1455 scanner: a ``$(…)``/backtick target that contains an UNQUOTED
    control operator (``;`` ``&&`` ``||`` ``|``) is now paren-balanced into ONE segment
    instead of mis-split on that operator — which CLOSES an additional fail-open (HEAD
    mis-split ``git 2>$(a; b) push`` into ``git  $(a`` + ``b) push`` so ``git_subcommand``
    never saw the ``push``); the nested ``a``/``b`` still surface via ``_substitutions``.
    So ``raw`` is byte-identical EXCEPT it is strictly SAFER on this class — never the
    other direction (locked by the ``$(;)``/``$(&&)``/``$(|)`` cases in the redirect-argv
    test's EXPLOITS).
    """
    pairs: list[tuple[str, str, list[str]]] = []
    begins: list[int] = []  # where each pair's text began in command
    ends: list[int] = []
    begin = 0
    raw_buf: list[str] = []
    argv_buf: list[str] = []
    redirs: list[str] = []
    i, n = 0, len(command)
    quote: str | None = None
    # Backslash escapes stay unmodelled when a `#` appears (the legacy scan
    # test_hash_escape_partition.py pins). Comments are modelled below, but not in
    # a command with a here-doc: the scan reads here-doc bodies as shell, and a
    # body's `#` line is data whose quotes the legacy scan pairs up; skipping it
    # there left a quote open past the terminator (MEASURED, 102 of 8,753 real
    # commands newly blind), and _heredoc_hidden_suffixes already fails closed.
    word_escapes = "#" not in command
    top = _TopLevel(command) if "<<" not in command else None
    while i < n:
        c = command[i]
        if quote:
            raw_buf.append(c)
            argv_buf.append(c)
            if quote == '"' and c == "\\" and i + 1 < n:
                raw_buf.append(command[i + 1])
                argv_buf.append(command[i + 1])
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if word_escapes and c == "\\" and i + 1 < n and command[i + 1] != "\n":
            # An escaped quote/operator is word data, not scanner state.
            raw_buf.extend(command[i : i + 2])
            argv_buf.extend(command[i : i + 2])
            i += 2
            continue
        if c in ("'", '"'):
            quote = c
            raw_buf.append(c)
            argv_buf.append(c)
            i += 1
            continue
        if top is not None and c == "#" and _starts_comment(command, i) and top.at(i):
            # A comment runs to end of line and nothing in it is scanner state: a
            # quote there opened one that swallowed the executed lines after it
            # (#3473). Kept in both buffers (raw carries override sigils); the
            # newline after it still splits.
            j = command.find("\n", i)
            j = n if j == -1 else j
            raw_buf.append(command[i:j])
            argv_buf.append(command[i:j])
            top.skip(j)
            i = j
            continue
        two = command[i : i + 2]
        if two in ("&&", "||"):
            pairs.append(("".join(raw_buf), "".join(argv_buf), list(redirs)))
            begins.append(begin)
            ends.append(i)
            raw_buf, argv_buf, redirs = [], [], []
            i += 2
            begin = i
            continue
        op_len = _redirect_operator_len(command, i)
        if op_len is not None:
            if _openers is not None and op_len == 2 and command[i + 1] == "<":
                _openers.append(i)
            # Drop a standalone leading fd digit-run from BOTH buffers (the '2' of
            # ` 2>`), but NOT a digit that ends a word (`push2>x` keeps 'push2'). The
            # trailing digits are mirrored in both buffers, so remove the same count.
            if c != "&":
                k = len(raw_buf)
                while k > 0 and raw_buf[k - 1].isdigit():
                    k -= 1
                if k < len(raw_buf) and (k == 0 or raw_buf[k - 1].isspace()):
                    ndel = len(raw_buf) - k
                    del raw_buf[k:]
                    del argv_buf[len(argv_buf) - ndel :]
            j = i + op_len
            while j < n and command[j] in (" ", "\t"):  # gap before the target
                j += 1
            t = command[j] if j < n else ""
            tnext = command[j + 1] if j + 1 < n else ""
            # A process substitution as the target (`<(…)`, `>(…)`) begins with a
            # metachar the plain consumer would stop on — leave it in BOTH views (it
            # executes, like any substitution); consume only the operator.
            if t in ("<", ">") and tnext == "(":
                if _targets is not None:
                    _targets.append((i, command[i : i + op_len], None))
                raw_buf.append(" ")
                argv_buf.append(" ")
                i = j
                continue
            j0 = j
            if j < n and t not in _TARGET_STOP:
                j = _redirect_target_end(command, j0, n)
            target = command[j0:j]
            if _targets is not None:
                _targets.append((i, command[i : i + op_len], target))
            if "$" in target or "`" in target:
                # Expansion-carrying target: KEEP in raw (nested command stays visible
                # to the destructive guard via _substitutions), EXCLUDE from argv_src so
                # it cannot spoof the subcommand. Record it for observability.
                raw_buf.append(" ")
                raw_buf.append(target)
                argv_buf.append(" ")
                redirs.append(target)
            else:  # plain filename target — dropped from both views
                raw_buf.append(" ")
                argv_buf.append(" ")
            i = j
            continue
        if c in (";", "|", "&", "\n"):
            if c == "\n" and _splits is not None:
                _splits.append(i)
            pairs.append(("".join(raw_buf), "".join(argv_buf), list(redirs)))
            begins.append(begin)
            ends.append(i)
            raw_buf, argv_buf, redirs = [], [], []
            i += 1
            begin = i
            continue
        raw_buf.append(c)
        argv_buf.append(c)
        i += 1
    pairs.append(("".join(raw_buf), "".join(argv_buf), list(redirs)))
    begins.append(begin)
    ends.append(n)
    if _ranges is not None:
        _ranges.extend((b, e, bool(r.strip())) for (r, _, _), b, e in zip(pairs, begins, ends, strict=True))
    if _starts is not None:
        _starts.extend(
            b + len(r) - len(r.lstrip())
            for (r, _, _), b in zip(pairs, begins, strict=True)
            if r.strip()
        )
    return [
        _ParsedSegment(raw=r.strip(), argv_src=a.strip(), redirects=tuple(d))
        for (r, a, d) in pairs
        if r.strip()  # filter on RAW — keeps the exact set/alignment split_segments had
    ]


def split_segments(command: str) -> list[str]:
    """Executed-segment raw strings after only proven data-heredoc bodies are excised.

    All redirect/quote/comment semantics live in ``parse_segments``. Kept as the
    stable ``list[str]`` API the cwd/occurrence consumers iterate.
    """
    return [p.raw for p in parse_segments(_excised_text(command))]


def has_top_level_pipe(command: str, *, count_substitutions: bool = False) -> bool:
    """Whether *command* contains a real top-level shell PIPE (``a | b``).

    Quote-, redirect-, and substitution-aware: a ``|`` inside a quoted string (a jq
    program, ``grep -F '|'``), a ``||`` control operator, a ``>|`` redirect operator,
    or a command substitution ``$( … )`` / ``` `…` ``` (whose output is CAPTURED, not
    streamed to the swallowed background stdout — ``RESULT=$(cmd | filter)``) is NOT a
    background pipe. A bare subshell ``(cmd | x)`` DOES stream to the background stdout,
    so its ``|`` still counts. Used by the run_in_background guard: a piped background
    command's stdout is swallowed, so ONLY a genuine streamed pipe should block it.

    Residual (accepted for a CONVENIENCE guard — friction, not a sandbox): the quote
    model still mirrors ``split_segments``, so a quote that is backslash-escaped OUTSIDE
    quotes (``printf %s \\"foo | cat``), a stray quote char in a ``#`` comment or a
    ``<<EOF`` heredoc body, or a ``|`` in a ``case`` pattern can MISread — OVER-reading
    (``case`` ``|`` looks like a pipe) or UNDER-reading (a swallowed quote hides a later
    pipe). Never a security bypass either way (an over-read is a reworked command, an
    under-read re-exposes the empty-output footgun this guard usually prevents); closing
    these fully is the unbounded quote-parsing tail shared with ``split_segments``.

    ``count_substitutions`` inverts the ``$( … )`` rule, and exists because the two
    consumers need OPPOSITE answers about the same syntax. The background-output guard
    (default, ``False``) is right to skip them: ``RESULT=$(cmd | filter)`` captures its
    output, so nothing is swallowed. The pipe-STATUS guard needs ``True``: bash defines
    an assignment-only command's status as the status of the command substitution, so
    ``rc=$(prog | tail); echo $?`` reads the FILTER's status — exactly the footgun that
    guard exists to flag, and invisible while substitutions are skipped. Kept as one
    scanner with a flag rather than a second copy: two hand-rolled shell scanners drift,
    and this file's whole purpose is that there is one.
    """
    i, n = 0, len(command)
    quote: str | None = None
    subst_depth = 0  # inside $( … ): its output is CAPTURED, not streamed to bg stdout
    in_backtick = False
    while i < n:
        c = command[i]
        if quote:
            if quote == '"' and c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if in_backtick and not count_substitutions:  # `…` output captured: not a bg pipe
            if c == "`":
                in_backtick = False
            i += 1
            continue
        if c in ("'", '"'):
            quote = c
            i += 1
            continue
        if c == "`":
            in_backtick = not in_backtick
            i += 1
            continue
        if (
            c == "$" and i + 1 < n and command[i + 1] == "("
        ):  # $( … ) opens a capturing substitution
            if not count_substitutions:
                subst_depth += 1
            i += 2
            continue
        if c == ")" and subst_depth > 0:
            subst_depth -= 1
            i += 1
            continue
        if command[i : i + 2] in ("&&", "||"):  # control operators, not a pipe
            i += 2
            continue
        op_len = _redirect_operator_len(command, i)
        if op_len is not None:  # a redirect operator (incl. ``>|``) — skip it whole
            i += op_len
            continue
        # A `|` inside $()/backtick is captured (not a bg pipe); a bare subshell `(…)`
        # streams to the background stdout, so its `|` DOES count (subst_depth stays 0).
        if c == "|" and subst_depth == 0:
            return True
        i += 1
    return False


#: The blanks before which bash starts a comment. Python's ``isspace`` also counts
#: CR, VT, FF, NEL and NBSP, which bash reads as word characters: ``msg<VT># x``
#: passes ``# x`` on as arguments.
_SHELL_BLANKS = frozenset(" \t\n")


def _comment_start(seg: str, *, strict: bool = True) -> int | None:
    """Offset of the ``#`` that starts this segment's comment, or None.

    Strict: the legacy quote scan plus backslash escapes outside quotes, which bash
    honours (``\\'`` is a literal quote, not the start of one), and bash's blanks.
    Not strict: the scan main has always used. Neither is bash: each misreads some
    text the other gets right, so a caller that ALLOWS anything on the answer combines
    both in the conservative direction rather than trusting either."""
    quote: str | None = None
    prev_ws = True
    i, n = 0, len(seg)
    while i < n:
        c = seg[i]
        if quote:
            if quote == '"' and c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == quote:
                quote = None
            prev_ws = False
            i += 1
            continue
        if strict and c == "\\" and i + 1 < n:
            prev_ws = False
            i += 2
            continue
        if c in ("'", '"'):
            quote = c
            prev_ws = False
            i += 1
            continue
        if c == "#" and prev_ws:
            return i
        prev_ws = c in _SHELL_BLANKS if strict else c.isspace()
        i += 1
    return None


#: Text the legacy scans act on outside quotes: separators, redirections, a comment
#: start, a line end, a backtick.
_LEGACY_METAS = frozenset("#;&|<>\n`")


def _dq_body_misread(seg: str, i: int, end: int) -> bool:
    """Whether the legacy scans misread a double-quoted substitution ``seg[i:end]``.

    They do not model substitutions, so a ``"`` in the body closes the outer quote
    early and the next one reopens it. That is harmless only when the text they then
    see as unquoted holds nothing they act on, and the pairing ends back inside the
    outer quote, as bash does (``"$(basename "$f")"``). Otherwise the misread can hide
    a separator or forge a comment (``"$(printf "x # review-override")"``)."""
    if '"' not in seg[i:end]:
        return False
    quote: str | None = '"'
    parens = 0
    j = i
    while j < end:
        c = seg[j]
        if quote == '"':
            if c == "\\":
                j += 2
                continue
            if c == '"':
                quote = None
        elif quote == "'":
            if c == "'":
                quote = None
        elif c in ("'", '"'):
            quote = c
        elif c == "\\" or c in _LEGACY_METAS:
            return True
        elif c in "({":
            parens += 1
        elif c in ")}":
            parens -= 1
        j += 1
    return quote != '"' or parens != 0


def _segment_unproven(seg: str, escapes_modelled: bool = True) -> bool:
    """Whether a boundary in this segment is one the legacy scans cannot be trusted on.

    Refusal only: a True never makes anything readable, and extraction is unchanged,
    so a substitution is still parsed wherever it was. Each case was measured against
    bash with a command main showed neither run nor refused (#3713):

    - the segment's comment has a newline after it: a quote in the comment carried the
      scan past the line end, so the lines after it were cut off with the comment;
    - outside double quotes, a backslash before ``$(``, before a backtick when another
      backtick is in the segment, or before a quote in a segment holding a
      substitution (#3635); and before any quote when the segmenter is not modelling
      escapes (``escapes_modelled``: it does only for text with no ``#``), since the
      quote it then opens can swallow a separator and the command after it;
    - a backtick body holding a backslash;
    - a double-quoted substitution the legacy scans misread (``_dq_body_misread``).

    A body containing ``<<`` is left to ``_heredoc_hidden_suffixes``, which owns
    here-doc bodies; the scan here would read the body as shell. A substitution that
    never closes is not refused: bash runs nothing from that line on, and the lines
    before it are segments already."""
    cut = _comment_start(seg)
    if cut is not None and "\n" in seg[cut:]:
        return True
    # argv drops seg[legacy:] as a comment the strict scan says bash does not read.
    # Refuse if that text could carry a flag or an expansion (`x\ # --force` pushes
    # with --force); text like ` #b` is only a word.
    legacy = _comment_start(seg, strict=False)
    dropped = "" if legacy is None or (cut is not None and cut <= legacy) else (
        seg[legacy : len(seg) if cut is None else cut]
    )
    if any(ch in dropped for ch in "-$`"):
        return True
    has_opener = "$(" in seg or "`" in seg
    quote: str | None = None
    i, n = 0, len(seg)
    while i < n:
        c = seg[i]
        if quote == "'":
            if c == "'":
                quote = None
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            nxt = seg[i + 1]
            # A lone escaped backtick has nothing to pair with; beside another one the
            # extraction pairs them and misses the real substitution.
            if quote is None and (
                seg.startswith("$(", i + 1)
                or (nxt == "`" and seg.count("`") > 1)
                or (has_opener and nxt == "'")
                or (not escapes_modelled and nxt in ("'", '"'))
            ):
                return True
            i += 2
            continue
        if c in ("'", '"'):
            quote = None if quote == c else (quote or c)
            i += 1
            continue
        if c == "$" and seg.startswith("$(", i):
            end = _command_sub_end(seg, i, n)
            if "<<" not in seg[i:end] and quote == '"' and _dq_body_misread(seg, i, end):
                return True
            i = end
            continue
        if c == "`":
            close = seg.find("`", i + 1)
            if close == -1:
                return False
            body = seg[i + 1 : close]
            if "<<" not in body and (
                "\\" in body or (quote == '"' and _dq_body_misread(seg, i, close + 1))
            ):
                return True
            i = close + 1
            continue
        i += 1
    return False


def _trusted_bodies(
    command: str, bodies: list[tuple[int, int, int]]
) -> list[tuple[int, int]]:
    """The here-doc bodies whose lines are data to bash, as ``(start, end)``.

    The openers come from the legacy scan, which records a ``<<`` that bash reads as
    quoted text (after ``\\'``) or as part of a comment, and those bodies hold lines
    bash runs. A body is kept only when ``_TopLevel``, the bash-like pass, places its
    opener outside every quote and nesting, no ``#`` precedes it on its line, and it
    does not sit inside a body already kept (there it is data). Dropping one only
    removes the relief: its lines are checked like any others."""
    top = _TopLevel(command)
    kept: list[tuple[int, int]] = []
    starts: list[int] = []
    for opener, start, end in sorted(bodies):
        # Kept bodies are disjoint and ascending (an opener inside one is skipped),
        # so a bisect finds the only one that could hold this opener.
        k = _bisect_right(starts, opener) - 1
        if k >= 0 and opener < kept[k][1]:
            continue  # a `<<` inside an earlier body is that body's data, no opener
        line = command.rfind("\n", 0, opener) + 1
        if top.at(opener) and "#" not in command[line:opener]:
            kept.append((start, end))
            starts.append(start)
    return kept


def _strip_trailing_comment(seg: str) -> str:
    """Remove an unquoted ``#`` comment (blank-preceded or at start) to EOL.

    The cut main has always made, deliberately: argv must not change in either
    direction. A cut moved earlier drops words bash passes (``--force`` after
    ``${x:+ \\' # }``), and one moved later keeps words bash never passes (a
    ``--help`` that would skip a gate). Where the strict and legacy scans disagree,
    ``_segment_unproven`` refuses instead."""
    cut = _comment_start(seg, strict=False)
    return seg if cut is None else seg[:cut]


# The recognized ack/override sigils. A trailing comment may carry several of these
# together (`# depth-ack review-override`), so the leading run of the comment is allowed to
# contain any of them; the FIRST prose token ends the run. Kept in sync with the
# sigils actually passed to has_trailing_override across the guard hooks.
_KNOWN_SIGILS = (
    "review-override",
    "depth-ack",
    "ci-override",
    "stale-review-override",
    "scheduled-review-override",
    # git_push_guard: accept a Devin/CodeRabbit review AT HEAD in Codex's place,
    # with the owner's approval given in conversation (2026-09-24). Tried when
    # stale-review-override's freshness half does not stand (2026-12-14).
    "substitute-review",
    # git_push_guard: merge a rebuild of a sent-back PR that lacks its rework
    # acknowledgement or `## Rework` section. Needs the owner's yes; logged.
    "rework-override",
    "delivery-override",
    # git_push_guard: merge while main's CI has not settled (#5026). Owner's yes; logged.
    "main-batch-override",
    "discard-override",
    # pr_open_review_gate: open a PR with no independent review, on the owner's yes in
    # conversation. Refused when no owner is present (dispatched or builder); logged.
    "pr-review-waived",
    # pr_open_review_gate: open a PR whose spec-named review graded a contradiction
    # material, on the owner's yes to a question prompt. Refused with no owner present; logged.
    "departure-approved",
    # Both were passed to has_trailing_override from the day they shipped but never
    # listed here, so the "kept in sync" claim above was false. The consequence is
    # silent and asymmetric: the sigil queried FOR ITSELF still matches, so nothing
    # looked broken, while an unlisted token written FIRST reads as prose and ends
    # the leading run — disabling every sigil after it. NOTE this widens ACCEPTANCE
    # as well as detection, in the fail-open direction, and the reach is wider than
    # the merge gate; the PR that added them enumerates the combinations that flip.
    # A test derives this set from the consumers themselves (an ast walk over
    # scripts/, not just scripts/hooks/ — review_enforcement_commit.py lives
    # outside that directory and is the only place two of the declared sigils are
    # queried, and two guards pass their sigil as a module constant a literal scan
    # cannot see), and asserts the set matches in BOTH directions, so neither a
    # missing declaration nor an unwarranted one can ship unnoticed.
    "merge-to-main-override",  # git_push_guard: local `git merge` onto main/master
    "full-suite-ok",  # full_suite_guard: run the whole pytest suite locally
    # Kept so stale worktrees parsing the former terminal sigil do not become
    # order-dependent during an update. Current gates never authorize on it.
    "final-round-accept",  # legacy review-terminal compatibility
    # git_push_guard: `floor-accept=<id>[,<id>]`, the owner's yes for named floor
    # findings. Read through trailing_sigil_ids; the bare token waives nothing.
    "floor-accept",
    # git_push_guard: `cli-review=<file>`, a CLI reviewer's evidence file at the
    # exact head stands in for Codex on the owner's yes in conversation. Read
    # through trailing_sigil_value; refused when dispatched; logged.
    "cli-review",
    # review_enforcement_commit: commit on main in a repository repo_scope proves is
    # NOT Genesis's (class `other`). Clears Rule 1 only, only there; logged.
    "other-repo-main",
)


def _token_is_sigil(tok: str, sigil: str) -> bool:
    """Whether ``tok`` IS the sigil token — the sigil optionally followed by
    punctuation (``review-override:``), but NOT a prefix of a longer word-token
    (``review-override-x``)."""
    return bool(re.match(re.escape(sigil) + r"(?![-\w])", tok))


def _has_trailing_override(seg: str, sigil: str = "review-override") -> bool:
    """Whether the segment carries a genuine ``# <sigil>`` comment.

    The ``#`` must open a real comment (outside quotes, preceded by whitespace),
    so a token buried in a quoted message word does not count. ``sigil`` selects
    which override token to detect (``review-override`` by default; the CI-status
    merge gate passes ``ci-override``).

    The sigil must appear in the LEADING contiguous run of recognized ack/override
    tokens: `# review-override: accepted P2s` (sigil first, prose follows) and
    `# depth-ack review-override` (a run of two sigils — each satisfies its own check)
    both count, but `# not a review-override` / `# see review-override docs` do NOT
    — a prose token ahead of the sigil ends the run. This keeps independent acks
    able to coexist without letting an incidental or negated prose mention waive
    the gate.

    The answer is the legacy scan AND the strict one, so an override counts only
    where main also counted it: the strict scan's own boundaries (a substitution's
    close, read without comments) are not bash's either, and acting alone it once
    honoured a sigil main refused (``$(true # ) # sigil`` + newline + ``)``).
    """
    return _override_scan(seg, sigil, strict=False) and _override_scan(seg, sigil, strict=True)


def _override_scan(
    seg: str, sigil: str, *, strict: bool, found: list[str] | None = None
) -> bool:
    """One reading of :func:`_has_trailing_override`. Not strict: main's scan.

    ``found``, when given, receives the matched token, so a valued sigil is read
    from the exact token this scan accepted.
    """
    quote: str | None = None
    prev_ws = True
    i, n = 0, len(seg)
    while i < n:
        c = seg[i]
        if quote:
            if quote == '"' and c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == quote:
                quote = None
            prev_ws = False
            i += 1
            continue
        if strict and c == "\\" and i + 1 < n:
            # An escaped quote outside quotes is a literal to bash, and the scan
            # cannot follow where bash's real quotes then go (`\"x" # sigil"` holds
            # no comment). Waive nothing rather than guess.
            if seg[i + 1] in ("'", '"'):
                return False
            prev_ws = False
            i += 2
            continue
        if c in ("'", '"'):
            quote = c
            prev_ws = False
            i += 1
            continue
        # A `#` inside a substitution is that command's comment, not this segment's.
        if strict and c == "$" and seg.startswith("$(", i):
            i = _command_sub_end(seg, i, n)
            prev_ws = False
            continue
        if strict and c == "`":
            close = seg.find("`", i + 1)
            i = n if close == -1 else close + 1
            prev_ws = False
            continue
        if c == "#" and prev_ws:
            for tok in seg[i + 1 :].split():
                if _token_is_sigil(tok, sigil):
                    if found is not None:
                        found.append(tok)
                    return True  # the queried sigil, reached within the leading run
                if not any(_token_is_sigil(tok, s) for s in _KNOWN_SIGILS):
                    return False  # a prose token ends the leading run of sigils
                # else: a DIFFERENT recognized sigil — still in the run, keep scanning
            return False
        prev_ws = c in _SHELL_BLANKS if strict else c.isspace()
        i += 1
    return False


def has_trailing_override(seg: str, sigil: str = "review-override") -> bool:
    """Public alias of :func:`_has_trailing_override` for sibling hooks."""
    return _has_trailing_override(seg, sigil)


def trailing_sigil_ids(seg: str, sigil: str) -> tuple[frozenset[int], bool]:
    """``(ids, malformed)`` from a genuine trailing ``# <sigil>=<id>[,<id>]``.

    Same comment-position rules as :func:`has_trailing_override`. Only the exact
    comma-separated decimal form yields ids: a bare sigil, ``sigil:``, a trailing
    comma or any other value yields none and reports ``malformed``, so a mistyped
    acceptance can never read as an acceptance of something else.
    """
    token: list[str] = []
    if not (
        _override_scan(seg, sigil, strict=False)
        and _override_scan(seg, sigil, strict=True, found=token)
    ):
        return frozenset(), False
    match = re.fullmatch(re.escape(sigil) + r"=([0-9]{1,20}(?:,[0-9]{1,20})*)", token[0])
    if match is None:
        return frozenset(), True
    return frozenset(int(i) for i in match.group(1).split(",")), False


def trailing_sigil_value(seg: str, sigil: str, value_re: str) -> tuple[str | None, bool]:
    """``(value, malformed)`` from a genuine trailing ``# <sigil>=<value>``.

    Same comment-position rules as :func:`trailing_sigil_ids`. ``value`` is set
    only when the token is exactly ``<sigil>=`` plus a value ``value_re`` matches
    in full; a bare sigil, ``sigil:``, a quoted or otherwise bad value yields
    ``(None, True)``. A segment without the sigil yields ``(None, False)``.
    """
    token: list[str] = []
    if not (
        _override_scan(seg, sigil, strict=False)
        and _override_scan(seg, sigil, strict=True, found=token)
    ):
        return None, False
    match = re.fullmatch(re.escape(sigil) + "=(" + value_re + ")", token[0])
    if match is None:
        return None, True
    return match.group(1), False


def _ansi_c_spans(text: str, _locale: list[int] | None = None) -> list[tuple[int, int, str, bool]]:
    """Locate bash ANSI-C ``$'...'`` quoting spans in SHELL-WORD context.

    Returns ``(start, end, content, has_escape)`` per span, where ``end`` is the
    index past the closing ``'`` and ``content`` is the raw bytes between the
    quotes. ``has_escape`` is True if the span contains a backslash escape.

    Only spans OUTSIDE single- and double-quoted regions are ANSI-C: bash does
    NOT treat ``$'...'`` as ANSI-C inside ``"..."`` (there it is a literal ``$``
    followed by a quoted string), and everything inside ``'...'`` is literal.
    Getting this dq/sq state right is what keeps the scan off heredoc-body and
    quoted text. MEASURED to matter (author, 2026-09-04, over a corpus of 38,140
    real Bash commands harvested from this install's CC transcripts): a naive
    ``$'`` scan flagged 89, dq-awareness cut that to 45, and the residue is
    almost entirely heredoc bodies. Heredoc bodies are NOT excluded here, and
    saying so plainly matters: :func:`parse_segments` has no heredoc state, so a
    body line is already segmented as a command TODAY — MEASURED on origin/main,
    a ``cat <<'EOF'`` body line holding a plain gated git command resolves to a
    ``('git', <verb>)`` segment and is over-blocked with or without this decode.
    The decode makes the ANSI-C form CONSISTENT with that pre-existing plain-form
    over-block; it does not create the class, and the direction is over-block,
    never fail-open. Heredoc-awareness belongs in :func:`parse_segments` (where
    it fixes both forms at once, and must distinguish a DATA receiver like
    ``cat`` from an EXECUTING one like ``bash <<'EOF'``, whose body bash really
    does run) — tracked separately, not bolted on here. The counts are provenance
    for the design choice, not a runtime invariant; the invariant is the
    dq/sq/backslash state machine below, which a security review verified against
    bash's own rules.

    ``_locale``, when given, also collects the index of every ``$`` that opens bash
    LOCALE quoting (``$"..."``) at word level, from this same walk and quote state
    rather than a second model of them (see :func:`_locale_reading`). The spans
    returned are the same with or without it.
    """
    spans: list[tuple[int, int, str, bool]] = []
    i, n = 0, len(text)
    in_sq = in_dq = False
    expansion = -2  # the last word-level `$` that starts an expansion of its own
    while i < n:
        c = text[i]
        if in_sq:
            if c == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            if c == "\\" and i + 1 < n:  # backslash escapes the next char in "..."
                i += 2
                continue
            if c == '"':
                in_dq = False
            i += 1
            continue
        if c == "\\" and i + 1 < n:  # word-level escape, e.g. \$ — not an opener
            i += 2
            continue
        if c == '"':
            in_dq = True
            i += 1
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "'":
            j = i + 2
            content: list[str] = []
            has_escape = False
            while j < n and text[j] != "'":
                if text[j] == "\\" and j + 1 < n:  # ANSI-C escape (incl. \' \\)
                    has_escape = True
                    content.append(text[j : j + 2])
                    j += 2
                    continue
                content.append(text[j])
                j += 1
            if j >= n:
                # UNTERMINATED ``$'...`` — bash rejects the whole command, so
                # there is no "verb bash runs" to decode. Recording a span here
                # would turn invalid syntax into valid argv
                # (``--$'no-verify`` -> ``--no-verify``) and hand a hard policy
                # verdict to a command that never runs. Leaving it untouched
                # makes shlex fail, so :func:`untokenizable` routes the command
                # to the caller's fail-closed/approval net, which is where an
                # unparseable command belongs. Nothing after an unterminated
                # opener can be a further span, so stop scanning.
                break
            end = j + 1
            spans.append((i, end, "".join(content), has_escape))
            i = end
            continue
        if c == "'":
            in_sq = True
            i += 1
            continue
        if c == "$":
            # `$$` is the shell's pid parameter, so the second sign of a pair opens
            # nothing (`$$"x"` is the pid, then plain quotes) and the sign after the
            # pair starts afresh. One comparison per character: no rescan.
            if expansion == i - 1:
                expansion = -2
            else:
                expansion = i
                if _locale is not None and text.startswith('"', i + 1):
                    _locale.append(i)
        i += 1
    return spans


def _locale_openers(text: str) -> list[int]:
    """The index of every ``$`` in ``text`` that opens ``$"..."`` locale quoting."""
    found: list[int] = []
    _ansi_c_spans(text, found)
    return found


def _decode_escape_free_ansi_c(text: str) -> str:
    """Rewrite ESCAPE-FREE ``$'...'`` spans to a plain-quoted literal of content.

    shlex does not implement ANSI-C decoding: it strips the quotes from
    ``$'push'`` but LEAVES the ``$``, yielding the token ``$push`` — one
    character off from what bash runs (``push``). That is enough to hide a verb
    (``git $'push'``) or a flag (``git commit --$'no-verify'``) from every gate
    that reads the resolved subcommand/flag. Rewriting the span to what bash
    would produce restores the parser's fidelity to the shell, so the ordinary
    gate fires its ordinary verdict.

    ONLY the escape-free case is rewritten, and deliberately so: a span with a
    backslash (``$'\\x70...'`` hex, ``$'\\n'``) needs the full bash ANSI-C escape
    grammar to decode, and a PARTIAL decoder is the exact "false confidence from
    partial coverage" failure a sibling review flagged. Escape-bearing spans are
    left untouched here and reported untrustworthy by :func:`untokenizable`, so
    they route to the caller's fail-closed net rather than a guessed decode.
    """
    spans = _ansi_c_spans(text)
    if not spans:
        return text
    out: list[str] = []
    last = 0
    for start, end, content, has_escape in spans:
        out.append(text[last:start])
        out.append(text[start:end] if has_escape else shlex.quote(content))
        last = end
    out.append(text[last:])
    return "".join(out)


def _argv(seg: str) -> list[str]:
    """shlex argv of a comment-stripped segment; naive split on tokenizer error.

    ANSI-C ``$'...'`` spans are decoded to their bash value FIRST, so a verb or
    flag hidden in one (``git $'push'``, ``--$'no-verify'``) resolves to the
    token bash actually runs rather than the ``$``-prefixed token shlex leaves.
    Decoding precedes comment-stripping so a ``#`` inside a decoded span is
    re-quoted and cannot be mistaken for a trailing comment.
    """
    core = _strip_trailing_comment(_decode_escape_free_ansi_c(seg))
    try:
        return shlex.split(core)
    except ValueError:
        return core.split()


def words_with_quoting(seg: str) -> list[tuple[str, bool]] | None:
    """Each shell word of one segment, with whether bash saw it quoted WHOLE.

    ``("x=a b", True)`` for ``'x=a b'``; ``("--in=a", False)`` for
    ``--in="a"``, whose prefix is unquoted. The word is :func:`_argv`'s; "quoted
    whole" comes from a second, quote-keeping tokenization of the same text, and
    only when that token is one quote pair whose inside is exactly the word.
    Anything else (an escape inside the quotes, a quote pair mid-word) reads as
    not quoted whole, which a caller treats as an operand. None when the two
    tokenizations disagree on the word count, or either fails: the caller then
    knows nothing about quoting and must fail toward checking.
    """
    core = _strip_trailing_comment(_decode_escape_free_ansi_c(seg))
    try:
        words = shlex.split(core)
        lex = shlex.shlex(core, posix=False)
        lex.whitespace_split = True
        lex.commenters = ""
        raws = list(lex)
    except ValueError:
        return None
    if len(raws) != len(words):
        return None
    out = []
    for word, raw in zip(words, raws, strict=True):
        q = raw[:1]
        whole = len(raw) >= 2 and q in ("'", '"') and raw[-1] == q and raw[1:-1] == word
        out.append((word, whole and q not in raw[1:-1]))
    return out


def untokenizable(command: str) -> bool:
    """True when ``shlex`` cannot cleanly tokenize the command.

    This is the blind-spot signal a guard consults when it is about to conclude
    "no gated segment found". ``_argv`` degrades to a naive split on the SAME
    ``ValueError`` silently, so ``analyze()`` can never self-report that its
    result is untrustworthy: an ordinary quoting construct is enough to shift
    segmentation off and drop a real, executing command from the parse, and the
    return value looks identical to "there was nothing to find".

    Reads the WHOLE raw command except for one strict, proven data-heredoc form:
    that body is removed to avoid the owner's ``204``/``212`` "cannot be parsed"
    refusals when a data receiver carries ordinary prose. Every other command
    remains unnormalized. An earlier broader pre-processing step suppressed
    prompts on a class of multi-line command, and MEASURABLY disarmed the signal:
    on a shape a developer writes without thinking, the command really ran
    (verified against a shimmed binary, so the proof was execution rather than
    parse) while the pre-processed text tokenized cleanly and the guard fell
    silent. The triggering shape is deliberately not written down — this file is
    public and the guard it protects is load-bearing.

    KNOWN COST, stated rather than hidden: ``_argv`` DOES normalize before its
    own tokenize (it strips trailing comments), so this probe over-reports
    relative to the very parser whose blind spot it reports — an unquoted
    comment alone can make a benign command look unparseable. Stripping here is
    NOT the fix: measured over 19,246 real commands, doing so erases a mention
    of a gated operation in 3 of them, because a stripper's model of where a
    comment begins is not the shell's and the two disagree in both directions.
    A cure that can only raise severity, never clear it, is tracked separately.

    That rule is now literal. An earlier revision folded ``\\<newline>`` to a
    SPACE before probing, which contradicted the paragraph above and was also
    simply wrong about bash — bash REMOVES a line continuation, joining the two
    halves into one word (``ec\\<newline>ho`` runs ``echo``), so replacing it
    with a space produced the reading furthest from what actually executes.
    MEASURED over 12,099 real commands: folding and not folding classify
    IDENTICALLY (339 un-tokenizable either way, zero commands differ), so the
    normalization bought nothing and is removed rather than documented.

    ANSI-C ``$'...'`` is handled in the analyze path, NOT here. shlex SUCCEEDS on
    ``$'push'`` but leaves the ``$`` (a token one char off from what bash runs),
    so :func:`_decode_escape_free_ansi_c` rewrites the escape-free case to what
    bash produces BEFORE tokenizing — the verb/flag then resolves normally and
    the ordinary gate fires. This function is deliberately NOT broadened to flag
    ANSI-C, because a benign ``$'...'`` in a MESSAGE argument
    (``git commit -m $'l1\\nl2'``) is legitimate and flagging it would over-ask;
    distinguishing verb-position from argument-position is exactly what the
    per-segment analyze path can do and a whole-command probe cannot. The one
    residual — a HEX-encoded verb (``$'\\x70\\x75\\x73\\x68'``), which the
    escape-free decode does not touch — is tracked separately rather than closed
    here with a message-hostile broadening.
    """
    return _raw_untokenizable(_excised_text(command))


def _raw_untokenizable(command: str) -> bool:
    # Default POSIX shlex raises only in quote/escape states (Python 3.12
    # Lib/shlex.py read_token). Absence of all three chars proves it cannot fail.
    if not any(c in command for c in "'\"\\"):
        return False
    try:
        shlex.split(command)
        return False
    except ValueError:
        return True


# Reserved words the segmenter does not model. CLOSED SET, and that is the whole
# reason this list is safe where a list of command CARRIERS would not be: the
# shell grammar fixes its reserved words, while the set of programs that take a
# command as an argument grows forever. Enumerating the first converges;
# enumerating the second is a race. Only words MEASURED to leave `analyze()`
# without the inner command are here — `if`/`while`/`for`/`select` and the
# grouping operators all resolve correctly and are deliberately absent, because
# every entry costs a fallback to coarse matching.

# WHY THIS MODULE HAS COST BOUNDS AT ALL
#
# Every guard is a hook registered with a wall clock (10s for the destructive and
# protected-path guards, 60s for the push guard). The official hook contract is
# explicit that a timed-out hook "doesn't block the tool call … don't count on a
# stalled hook to act as a gate". A guard that runs out of clock does not refuse — it
# PERMITS. So cost on this path is a correctness property, not a performance one.
#
# Cost has TWO independent axes and each needs its own bound, because neither
# subsumes the other. MEASURED, this parser, on `echo` + a pad:
#
#     one long token   65K 0.30s | 250K 2.65s | 450K 9.14s   (0.46 -> 2.03 s/100K)
#     many small tokens 65K 0.12s | 250K 0.48s | 450K 0.87s   (flat 0.19 s/100K)
#
# So cost is SUPERLINEAR in the length of a single token, and a 450K command with NO
# nesting at all costs 9.14s against a 10s registration. That cost is spent in the
# FIRST pass, before any recursion — which is why a budget checked between recursion
# levels cannot bound it, and why an earlier draft that tried to was abandoned.

#: The largest command this module will read. Bounds the unavoidable first pass.
#:
#: Calibrated against the TIGHTEST real path, which is not the one the individual
#: guards are registered on. `bash_safety_hook.sh` is registered at **5 seconds** and
#: delegates to `destructive_command_guard` AND `protected_paths_guard` SEQUENTIALLY,
#: so two full parses of the same command share a 5s budget. Sizing against a single
#: guard's 10s registration would have been calibrating against the loosest path and
#: calling it a margin.
#:
#: THIS CAP AND :data:`MAX_SUBSTITUTION_DEPTH` ARE CHOSEN TOGETHER, and neither
#: number means anything alone. The parser re-scans the remaining text at every level,
#: so the worst case an attacker can force is a command at exactly this cap nested to
#: exactly that bound — cost is length x levels. Measuring length at depth 0 and
#: calling it the cost curve is the specific mistake that produced a 64 KiB cap here,
#: which measured 0.86s at depth 0 and 5.46s at depth 8: OVER the 5s budget, i.e. the
#: fail-open this module exists to close, reintroduced by its own fix.
#:
#: AND THE DIVISOR IS FIVE PARSES, NOT TWO. `bash_safety_hook.sh` delegates to THREE
#: guards over the same command (destructive_command_guard, protected_paths_guard,
#: git_discard_guard), and git_discard_guard reaches three consumers that each analyse
#: it. An earlier revision of this comment claimed "two guards, two parses" and sized
#: the cap against that; MEASURED end to end, the pair it chose ran 6.12s against a 5s
#: registration. Two of those three duplicate parses are now memoised away
#: (`git_discard_guard._parse_once`), because bounding the INPUT does not help if the
#: same work is done three times.
#:
#: MEASURED end to end through the real hook — worst payload INSIDE both bounds (so
#: nothing short-circuits), ALLOWED by every guard (so nothing exits early), and
#: naming rm AND clean AND recurse so every delegation arm runs. Cap fixed at 48 KiB,
#: which is the floor set by the longest real command:
#:
#:     depth 6   3.08s   62% of budget   1.6x margin
#:     depth 5   2.67s   53%             1.9x margin   <- chosen
#:     depth 4   2.52s   50%             2.0x margin
#:
#: THIS TABLE IS THE ONLY PLACE THESE FIGURES ARE DERIVED. Two other files and a test
#: docstring used to restate the depth-5 row from memory, as 2.92s and 3.19s, so one
#: measurement appeared with three values and nothing said which was current — they
#: now point here instead. The reason a copy drifts is that the figure is
#: load-dependent: re-measured 2026-09-08 through the same path on a box under heavy
#: concurrent load, the depth-5 row came out at a 2.84s median over three runs with a
#: 2.80-3.25s spread, which is the same decision and a different number. Treat the row
#: as the scale at which the bound was chosen, and RE-MEASURE before quoting it as a
#: current fact.
#:
#: Depth 4 buys almost no time for meaningfully less headroom, so 5 is the balance:
#: 1.9x on the clock and 1.25x over the deepest nesting any real command reaches. That
#: second ratio read 1.67x, from a corpus whose deepest command was 3; the re-derivation
#: below finds one at 4, and a margin term is quoted against the DEEPEST observation
#: available, never the friendliest. Nothing reaches 5 in either corpus, so the bound
#: itself does not move — only the honesty of the margin does.
#: The asymmetry decides which side to buy margin on — exceeding a bound fails CLOSED
#: (a refusal), while exceeding the hook timeout fails OPEN (the command runs
#: unchecked), so the clock is the side that must not be shaved.
#:
#: Headroom: over 45,956 distinct real Bash commands from this install's history the
#: longest is 43,480 chars, so the cap is 1.13x that and fires on 0 of them. The cap
#: CANNOT go lower without refusing real work, which is why depth carries the tuning.
#:
#: THAT MAXIMUM IS METHOD-UNRECORDED and is deliberately no longer labelled MEASURED.
#: The re-derivation below, which DOES carry its method, finds a longest of 40,925 over
#: a corpus 2.65x larger — and a superset harvested the same way cannot have a smaller
#: maximum, so the two harvests are not the same population and 43,480 cannot be
#: re-checked from anything written down. It is kept rather than replaced because it is
#: the LARGER of the two, and every claim resting on it (the cap clears the longest real
#: command; the fixtures assert `longest_real < cap`) is the more conservative for using
#: it. The ratio is what the choice costs: 1.13x against 43,480, 1.20x against 40,925.
#: Quote whichever you can defend, and never present the unrecorded one as measured.
#:
#: RE-DERIVED 2026-09-08 with the method stated, because a denominator whose method is
#: not recorded cannot be checked — and this one could not be: two harvests taken in
#: the same session left 45,956 and 45,358 side by side in these files with nothing to
#: arbitrate them. Method: every `Bash` tool_use `input.command` in this install's CC
#: transcripts (`~/.claude/projects` and `~/.genesis/background-sessions`, 11,298
#: `.jsonl` files), deduplicated by exact string. That yields 121,927 distinct
#: commands, longest 40,925 chars: 0 above this cap, 9 above the old 32,768 one, and a
#: `Segment.depth` distribution of 91.4% / 7.9% / 0.7% / 16 commands / 1 command at
#: depths 0-4. Exactly one command in the whole corpus trips a bound, and it is a probe
#: typed while writing this note. So both bounds still fire on 0 real work at 2.65x the
#: denominator they were chosen on.
#:
#: READ THAT AS A SECOND OPINION, NOT AS A CORRECTION, because the two are not nested:
#: this harvest has 2.65x the COUNT and a SHORTER longest command (40,925 vs 43,480).
#: A corpus that merely grew could not do that, so the harvests differ in what they
#: admit, not only in when they were taken — which is the whole argument for recording
#: a method beside a denominator. Neither number is wrong; they are different
#: populations, and the cap sits above the longest command in BOTH.
#:
#: THIS CAP WAS 32,768 AND THAT WAS TOO SMALL — recorded because the mistake is
#: instructive rather than embarrassing. It was sized against an earlier corpus of
#: 20,514 commands whose longest was 14,682 chars, whence a claimed "2.2x headroom
#: and 0 fires". The full corpus is 2.2x larger and contains three commands ABOVE
#: 32,768 — all of them `cat > … <<EOF` here-docs writing review prose, a shape this
#: very workflow generates and the earlier corpus had simply not accumulated yet. A
#: cap is only as good as the corpus it was sized against, and a corpus keeps growing
#: after you measure it. The length headroom here is deliberately modest (1.13x)
#: because exceeding this bound ASKS rather than refuses — see _BLIND_OVER_LONG.
MAX_COMMAND_CHARS = 49_152

#: How deep :func:`analyze` will follow nested scripts and command substitutions.
#:
#: The second axis. The parser re-runs its whole scanner battery on near-identical
#: text at every level, so a command inside the length cap still multiplies by its
#: nesting depth — the cap alone leaves that unbounded, exactly as the depth bound
#: alone leaves the first pass unbounded. MEASURED end to end against the real
#: ``protected_paths_guard``, on a payload it genuinely refuses (a protected data
#: directory) padded with a quoted string to 65,400 chars, under its 10s timeout:
#:
#:     depth   0  exit 2 refused   0.46s
#:     depth  32  exit 2 refused   6.78s
#:     depth  48  exit 2 refused   9.96s
#:     depth 128  KILLED at 10s -> non-2 -> the tool call PROCEEDS
#:
#: With the bound the same payloads are flat at 2.0-2.1s and refused at every depth.
#: (Padding SHAPE moves these by 3.4x, so a depth quoted without a length AND a shape
#: is not a measurement.)
#:
#: 5 is chosen from data, not taste, and JOINTLY with :data:`MAX_COMMAND_CHARS` — see
#: the cost table there, because cost is length x levels and neither limit can be set
#: without the other. MEASURED over 45,956 distinct real commands, counting the depth
#: ``analyze`` ACTUALLY recurses to (``Segment.depth``, so ``bash -c`` wrappers and
#: substitutions both): 87.5% reach depth 0, 11.7% depth 1, 0.79% depth 2, and 7
#: commands reach depth 3. Nothing reaches 5. Re-derived 2026-09-08 over the larger
#: corpus recorded with :data:`MAX_COMMAND_CHARS`: 91.4% / 7.9% / 0.7%, 16 commands at
#: depth 3 and ONE at depth 4. Still nothing at 5, which is the clause the bound rests
#: on — but the deepest real command is 4 rather than 3, so quote the margin as 1.25x.
#:
#: This was 8, and came down twice: once when the cap went up, and again when the
#: end-to-end budget turned out to carry FIVE parses rather than two. The cap cannot
#: move (it is pinned above the longest real command), so this bound is the only
#: tuning lever left — see the measured table in MAX_COMMAND_CHARS.
#:
#: Note the units — this bound counts ``Segment.depth``, NOT how deep a command looks,
#: and the two differ per syntax because ``bash -c "$(…)"`` descends twice per level
#: while a bare ``$(…)`` descends once. MEASURED at this bound, the first nesting
#: level that reports over_nested:
#:
#:     bash -c "$(…)" x N   ->  N = 4
#:     $(…) x N             ->  N = 6
#:
#: (An earlier revision of this comment asserted 3, which was simply wrong — measure
#: it rather than deriving it from "twice per level", since the descent is not the
#: only thing that consumes a level.) Compare the bound against the measured
#: ``Segment.depth`` distribution above, never against an eyeballed nesting level.
MAX_SUBSTITUTION_DEPTH = 5


class BlindSpot(NamedTuple):
    """A reason this module cannot see everything a command would execute.

    ``cause`` is the phrase a guard drops into "this command <cause> and mentions
    …"; ``hint`` is the way OUT, which differs per cause and is the half that makes
    a refusal actionable rather than a wall. Guards supply their own op-specific
    framing around both — what counts as gated is theirs to say, why the parse is
    blind is ours.

    THE POLICY LIVES HERE, NOT IN THE CONSUMERS. The one remaining DECISION field (of
    the three fields below) is a verdict this module has already made, so a guard obeys
    a single boolean instead of re-deriving one from a string:

    ``bounds_induced`` — the SEGMENTS CANNOT BE TRUSTED, so none are returned: a
    BOUND stopped this parse, or (:data:`_BLIND_CONTINUATION`) the shell joins lines
    the parser keeps apart. The name predates the second cause; what consumers act on
    is the property both share — an empty segment list that means "not read", never
    "not present". As opposed to the pre-existing ``untokenizable`` case, whose
    segments are complete. "Blind" is not one thing: every guard's behaviour for an
    untokenizable command was already settled before the bounds existed, so a guard
    restoring what a bound took away must act on ``bounds_induced`` only. Widening to
    all three causes is a new over-block wearing the costume of a regression fix, and
    it was MEASURED as one: 209 of 1,367 real clean-mentioning commands and 161 of
    3,222 pytest-mentioning ones.

    THERE IS DELIBERATELY NO PER-AXIS SEVERITY FIELD. One existed briefly — a
    ``refuse`` flag letting the length bound ask where the depth bound refused — and
    removing it is the whole lesson of this design. It was wired into guards whose
    only verdicts are BLOCK and ALLOW, where "don't refuse" does not mean "ask", it
    means PERMIT: MEASURED, a real ``git clean -fd`` and a real
    ``git checkout --recurse-submodules .``, each padded past the length cap, went
    BLOCK -> ALLOW through both the guard and the shell hook — the first being the
    operation that guard's own header calls unrecoverable.

    That flag cost two review rounds and produced a fail-open in the very change meant
    to close fail-opens, and its entire benefit was hypothetical: it protected a long
    here-doc that MEASURES at 0 of 45,956 real commands. A distinction that no real
    input exercises, which every one of six call sites must choose correctly, and
    whose wrong choice is silent, is a defect generator rather than a feature. So the
    module answers exactly ONE question, the same way for everyone: was this parse cut
    short by a bound? A consumer that fails closed does so on that alone, and cannot
    pick the wrong axis because there is no axis to pick.

    THERE IS NO ``kind`` FIELD, deliberately. It was a string discriminator that
    consumers compared as ``kind != "untokenizable"``, and that comparison silently
    failed OPEN in two ways at once: it could not express "a bound fired AND
    tokenization failed", and a consumer that forgot it kept the old behaviour with
    no signal. Removing it makes every stale comparison an AttributeError at test
    time — loud, at the one moment a silent fail-open is affordable to catch.

    AND :data:`_BLIND_UNRESOLVED_VERB` DID NOT GET ONE EITHER. It looked as though
    it needed a field: one guard must treat that cause differently, because its
    engage-test is the operation's NAME in the raw text and this is the one cause
    that removes the name. A field here would have made every consumer choose
    again, silently, which is the generator this class already paid for once. The
    fact lives on :attr:`Segment.verb_unresolved` instead, and the guard that needs
    it reads that against its OWN list of gated programs. Which programs are gated
    is the guard's to say; why the parse is blind is ours.
    """

    cause: str
    hint: str
    bounds_induced: bool


_BLIND_UNTOKENIZABLE = BlindSpot(
    bounds_induced=False,  # predates the bounds; guards' behaviour already settled
    cause="cannot be parsed safely (e.g. ANSI-C $'...' quoting)",
    hint=(
        "an apostrophe in ordinary prose is what makes this unparseable, and "
        "re-quoting the here-doc cannot fix that — write the text to a file instead"
    ),
)

#: Deliberately does NOT name the depth, because there is no single true number to
#: name. The bound counts `Segment.depth`, and how many of those a level costs depends
#: on the syntax: MEASURED at the current bound, `bash -c "$(…)"` first trips at 4
#: nesting levels and a bare `$(…)` at 6 — the same figures the MAX_SUBSTITUTION_DEPTH
#: comment above records, which is the point of citing them in one place. (This said 5
#: and 7 and was simply wrong: two comments quoting the same measurement disagreed, so
#: a reader could not tell which was current. Re-measured through `analyze_checked` and
#: `over_nested`, which agree.) Any figure in this message would still be wrong for one
#: of the two shapes, and a reader can measure it — so describe the condition, not the
#: count.
_BLIND_OVER_NESTED = BlindSpot(
    bounds_induced=True,
    cause="nests scripts or command substitutions deeper than this parser follows",
    hint=(
        "flatten it — run the inner command as its own step, or write the text to a "
        "file. The parser stops descending so a crafted command cannot stall the "
        "guard past its timeout, and a guard killed by its timeout does not refuse"
    ),
)

_BLIND_OVER_LONG = BlindSpot(
    bounds_induced=True,
    cause=f"is longer than the {MAX_COMMAND_CHARS} characters this parser reads",
    hint=(
        "split it into separate steps, or write the payload to a file and pass the "
        "path. Nothing is parsed at all past this length — a prefix of a shell "
        "command is not a partial answer, it is a wrong one"
    ),
)

#: The parse SUCCEEDED and resolved a verb that is not the one bash runs. That is a
#: different failure from the other three, and worse than any of them: the others
#: leave the caller with nothing, this one leaves it with a confident wrong answer.
#: A gate reading it sees "no gated operation" and cannot tell that reading apart
#: from a command that genuinely has none.
#:
#: ``bounds_induced`` is False, and the reason is the same one it is False for
#: :data:`_BLIND_UNTOKENIZABLE`: that flag means "a bound cut this parse short", and
#: no bound fired here. The consumers that key on it exist to restore what a bound
#: took away, so claiming a bound to reach them would be a hard block wearing the
#: costume of a bounds regression — the exact substitution the ``refuse`` flag was
#: removed for. Consumers that ask a broader question (``blind is not None``) net
#: this cause as they net any other — which since the 2026-09-08 ruling is a
#: REFUSAL, not a prompt. MEASURED post-merge over this PR's own 14 hidden-verb
#: cases: block 14/14 interactive and 14/14 dispatched. An earlier revision of
#: this line said "an ASK where a human is present", which was true of the net
#: this branch was written against and false of the one it now lands on.
_BLIND_UNRESOLVED_VERB = BlindSpot(
    bounds_induced=False,
    cause=(
        "picks the operation it performs with a name the shell builds rather than "
        "one written out, so the guard cannot establish which operation that is"
    ),
    hint=(
        "write the subcommand out literally — a variable or a substitution belongs "
        "in an argument, where it does not decide which operation runs"
    ),
)

#: The SECOND cause that reaches the unresolved-verb predicate: every word is
#: readable, and one of the options before the verb is not classifiable, so
#: whether it consumes the next token — and therefore which word the verb is —
#: is unknown. Same blindness, and a DIFFERENT remedy: there is nothing to
#: "write out literally" here, so reusing the message above would name a rewrite
#: the session has already performed. That is not a cosmetic difference on a
#: hard block, where the message is the only route out.
_BLIND_UNCLASSIFIED_OPTION = BlindSpot(
    bounds_induced=False,  # no bound fired — same reasoning as the cause above
    cause=(
        "passes an option before the subcommand that this parser cannot classify, "
        "so it cannot tell whether that option consumes the next word and cannot "
        "establish which operation would run"
    ),
    hint=(
        "drop the unrecognised option, or run the command without it and set what "
        "it configures another way. If the option is legitimate and current, it "
        "belongs in the option tables in shell_parse (with the classification "
        "MEASURED against the installed binary, not read from help output)"
    ),
)

#: A word that decides WHICH PROGRAM runs is written in bash's locale quoting,
#: ``$"..."``. With no message catalog bash runs the text as written, and shlex,
#: which knows no such form, keeps the ``$``: so the parse names a program one
#: character off from the one bash runs, every gate looking for that program finds
#: none, and nothing else reports it (the word tokenizes cleanly). The verb-position
#: twin was already caught by :data:`_BLIND_UNRESOLVED_VERB`; this is the program.
#:
#: REPORTED, NOT DECODED. Reading the word as plain quotes is right only while no
#: translation applies: bash looks the string up in a message catalog chosen by
#: LC_MESSAGES, TEXTDOMAIN and TEXTDOMAINDIR, and ignores the dollar sign only in
#: the C or POSIX locale or when it finds no translation (bash(1), QUOTING, read
#: 2026-11-12). A decode would hand a hard policy verdict to a word that may not be
#: the one that runs. The untranslated reading is kept on
#: :attr:`Segment.locale_program` as a CANDIDATE, for a guard to test against its
#: own gated programs.
#:
#: NOT the measured exception beside :data:`_ALL_BLIND_SPOTS` (a program named by a
#: variable stays unreported): that one is ordinary work at volume, and this spelling
#: is not. It fires only when removing the locale quoting CHANGES the program the
#: wrapper walk resolves AND leaves a literal name, so ``$"..."`` in an argument, a
#: wrapper's value or the directory part of a path reports nothing.
#:
#: ``bounds_induced`` is False for the reason given at :data:`_BLIND_UNRESOLVED_VERB`:
#: no bound fired and the segments are complete.
#:
#: RESIDUAL, stated so it is not read as coverage: this cause reads the words that
#: choose the PROGRAM, :data:`_BLIND_UNRESOLVED_VERB` the words that choose the
#: operation, and :data:`_BLIND_LOCALE_SCRIPT` the ``-c`` and script operand of a
#: shell in ``_NESTED``. Any other locale-quoted option or operand is reported by
#: none of them; see the residual list at :data:`_BLIND_LOCALE_SCRIPT`.
_BLIND_LOCALE_PROGRAM = BlindSpot(
    bounds_induced=False,
    cause=(
        'uses $"..." locale quoting in the words that decide which program runs; '
        "the shell may translate such a word before it runs, so the guard cannot "
        "establish which program that is"
    ),
    hint=(
        "write the program name, and any wrapper or option before it, plainly (no "
        'quotes, or plain quotes); $"..." belongs in a message argument'
    ),
)

#: The same quoting one level down: a shell (``_NESTED``) handed the SCRIPT it runs
#: in ``$"..."``, or the ``-c`` that selects the script written that way
#: (``sh -c $"git push"``, ``bash $"-c" 'git push'``). shlex keeps the dollar sign,
#: so the parse reads the script as ``$git push``, a program held in a variable,
#: which is deliberately unreported (beside :data:`_ALL_BLIND_SPOTS`), or finds no
#: ``-c`` and no script at all. Bash, with no catalog, runs the plain text, and the
#: plain spelling of the same command was refused while this one was allowed.
#:
#: REPORTED, NOT DECODED, for the reason at :data:`_BLIND_LOCALE_PROGRAM`: a
#: translation may change the script before the shell runs it. The untranslated
#: reading is kept on :attr:`Segment.locale_script` as a CANDIDATE and is never
#: parsed into segments; :func:`locale_candidates` names the dispatchers it mentions
#: (a mention scan, refusal-only), which is how the push, commit and discard guards
#: refuse it. It fires only when the plain reading of the segment, through the same
#: wrapper walk and the same ``_nested_script``, finds a script that differs from
#: the one the parse found, so locale quoting INSIDE a plain-quoted script, or in a
#: shell's ``$0`` or positional arguments, reports nothing.
#:
#: Below :data:`_BLIND_LOCALE_PROGRAM`, so a command whose program word is also
#: locale-quoted keeps that cause and its hint; fixing the program word then
#: leaves this one to report.
#:
#: Both causes are also read inside a body the parse rebuilds from tokens (a
#: ``case`` arm, a function body, ``coproc``): see :func:`_plain_reading`.
#:
#: RESIDUAL, stated so it is not read as coverage. Not read: a locale-quoted
#: payload of any launcher outside ``_NESTED``, which is answered as its plain
#: spelling is (the ``_REPARSE_CARRIERS`` such as ``eval`` and ``su`` by the push
#: guard's carrier net on a gated mention; not at all for the launchers whose
#: plain payload this parse does not read either: a here-string or pipe into a
#: shell, ``parallel``, ``taskset``, ``ssh``,
#: ``trap``, ``at``, ``$SHELL -c``, a script passed as a positional argument or
#: built by a substitution, a program named by a variable), and a locale-quoted
#: option or operand of any other program. A guard that does not read blind spots
#: (the full-suite, worktree-removal, PR-open and issue-create guards) is not
#: changed by either cause. A guard whose business is not git or gh sees only this cause,
#: not what the candidate script runs, since the candidate is mention-scanned for
#: the dispatchers and nothing else.
_BLIND_LOCALE_SCRIPT = BlindSpot(
    bounds_induced=False,
    cause=(
        'passes a shell its script, or the -c that selects it, in $"..." locale '
        "quoting; the shell may translate that text before it runs it, so the "
        "guard cannot establish what the script runs"
    ),
    hint=(
        "write the -c option plainly and the script in plain quotes (single or "
        'double); $"..." belongs in a message argument'
    ),
)

#: A LINE CONTINUATION: an unescaped backslash immediately before a newline. The
#: shell DELETES the pair and runs the two lines as one command; the parser splits
#: there instead. So a verb on the far side of the split lands in a segment of its
#: own, and a guard searching the segments for its operation finds none — while the
#: shell runs it. MEASURED on the tree before this cause existed: four guards gave a
#: continued command a different verdict from the same command on one line.
#:
#: REPORTED, NOT MODELLED. The obvious fix is to join the lines as the shell does,
#: and an earlier attempt did: continuation groups, joined views, and readings for
#: here-doc bodies and shifted quotes. Three review rounds each found new defects in
#: that modelling, because a continuation's meaning depends on context the parser
#: does not track (inside single quotes the shell keeps the pair; inside a `#`
#: comment it ends the line). Refusing costs a rewrite; modelling cost a new defect
#: per round.
#:
#: ``bounds_induced`` is True because the consequence is the one a bound has: the
#: segments are not what the shell runs, so none are returned, and every consumer's
#: bounds branch refuses when its own early exit says the command names its
#: operation. Most guards reuse a refusal path they already had; the ones that used
#: to act on a withheld parse's segments (a snapshot, a worktree target, an advisory)
#: gained a small branch of their own, and the push guard recovers one fact
#: (:func:`unresolved_verb_programs`).
#:
#: DETECTED ANYWHERE, quoted or not, and WITHOUT COUNTING the backslashes. Counting
#: (an odd run joins, an even run is an escaped backslash and a real newline) is right
#: only for the command as typed. One layer down — a payload handed to another shell,
#: backticks, a heredoc fed to a shell — the outer layer halves the run first, so an
#: even run joins there. Any backslash directly before a newline is therefore
#: reported. That over-refuses a literal backslash inside single quotes and an even
#: run at the top level; both are answered by the same one-line hint.
#:
#: NOT EVERY LINE BREAK THE SHELL ACTS ON IS A NEWLINE CHARACTER IN THE TEXT, so this
#: detector does not claim to close the whole class; the remainder is tracked
#: separately.
#:
#: COST, measured over 86,684 recorded commands on one install, both trees run through
#: the real hooks against the same base: 373 commands (0.43%) are newly refused, each
#: with this hint, and none moves toward allowing.
_BLIND_CONTINUATION = BlindSpot(
    bounds_induced=True,
    cause=(
        "continues a line with a trailing backslash, which the shell joins into one "
        "command and this parser does not"
    ),
    hint=(
        "put the command on one line, or split it into separate commands. If the "
        "backslash is inside text you are writing (a message, a script body), write "
        "that text to a file instead"
    ),
)

#: Any run of backslashes directly before a newline — see :data:`_BLIND_CONTINUATION`
#: for why the run is not counted. The lookbehind anchors each attempt at the START
#: of a run, and that is load-bearing, not style: without it the engine retries from
#: every backslash inside a long run, which is quadratic. MEASURED, 40,000 backslashes
#: with no newline: 1.47 s unanchored, under 1 ms anchored — and this runs several
#: times per call on a hook path, where a hook killed by its timeout does not refuse.
_CONTINUATION_NL = re.compile(r"(?<!\\)\\+\n")


def has_continuation(command: str) -> bool:
    """Whether ``command`` contains a possible line continuation anywhere (see
    :data:`_BLIND_CONTINUATION` for why neither quoting nor the run's length is
    consulted)."""
    return _CONTINUATION_NL.search(command) is not None


def fold_continuations(text: str) -> str:
    """``text`` with every backslash run before a newline deleted, and the newline.

    A DECISION VIEW, never a verdict's parse input. It feeds :func:`mention_views`,
    which only decides whether a command MENTIONS an operation, and
    :func:`unresolved_verb_programs`, which can only ADD a refusal. Deleting the
    whole run rather than the shell's exact reduction is deliberate: every reader of
    this view also strips backslashes, so the difference cannot change a mention.
    """
    return _CONTINUATION_NL.sub("", text)


#: TEXT THE SHELL DECODES BEFORE IT RUNS. Inside ``$'…'`` quoting bash turns escapes
#: into characters (a newline, a letter, a byte by its code) before the word exists,
#: and this parser reads the escape as the characters it is spelled with. So a word,
#: or a separator in a payload handed to another shell, can be decoded into
#: existence where the parse sees none. Reported like a line continuation, and for
#: the same reason: bounds-type, no segments returned, because the segments are not
#: what the shell runs. Each consumer then refuses when its mention test, which
#: reads the decoded text too (:func:`mention_views`), names its operation.
#:
#: Only an escape that decodes to something OUTSIDE a small inert set counts (see
#: :data:`_ANSI_C_INERT`), so a terminal escape in a command that names nothing
#: gated is untouched. Anything else (a letter, a digit, a separator, whitespace, a
#: quote, punctuation, a byte the decoder cannot place) counts: the list of what is
#: harmless is the closed one, so a character nobody listed fails closed. A command
#: that names nothing gated is refused by no guard either way; the set only decides
#: what a command that DOES name a gated operation may carry.
#:
#: COST, measured over 82,442 recorded commands on one install, both trees run through
#: the real hooks against the same base: 87 commands (0.106%) that no guard refused
#: before are refused now, and none moves toward allowing. 79 are here-documents or
#: ``python -c`` scripts whose text quotes the syntax, most of them about this
#: parser; 3 are ordinary tab escapes (a field separator) in a command that also
#: names a checked operation; 5 are shell scripts that build text with an escape or
#: quote the syntax. The hint names the file remedy.
_BLIND_BUILT_ESCAPE = BlindSpot(
    bounds_induced=True,
    cause=(
        "builds part of its text from an escape inside $'...' quoting, which the "
        "shell decodes before it runs and this parser does not"
    ),
    hint=(
        "write that text out plainly instead of as an escape. If the escape is "
        "inside text you are writing (a message, a script body), write that text "
        "to a file instead"
    ),
)

_BLIND_BASH53_SUBSTITUTION = BlindSpot(
    bounds_induced=True,
    cause=(
        "contains the text `${` followed by a space, tab, newline or `|`, which bash 5.3 "
        "runs as a command and this parser does not model"
    ),
    hint=(
        "use $(...), or if it is only text (a message, a script body), write that text to "
        "a file instead"
    ),
)

#: bash 5.3's ``${ cmd; }`` and ``${| cmd; }``, which an older bash refuses. REPORTED,
#: NOT MODELLED, for the reason :data:`_BLIND_CONTINUATION` is. Reading one takes knowing
#: where it closes, which depends on comments and here-docs in its body, and what follows
#: it still runs: a body that expands to nothing leaves the rest as the command. So this
#: reads the text alone, in quotes or not, which means a mention in single quotes or a
#: comment is refused too. MEASURED: 24 of 158,389 distinct Bash commands across one
#: install's session transcripts held such text at all, and of 127 bytes tried after
#: `${` on real bash 5.3, exactly these 4 ran a command. A here-doc whose body is proven
#: data was excised before this sees it.
_BASH53_SUBSTITUTION = re.compile(r"\$\{[ \t\n|]")


def has_bash53_substitution(command: str) -> bool:
    """True when :data:`_BLIND_BASH53_SUBSTITUTION` applies to this text."""
    return _BASH53_SUBSTITUTION.search(command) is not None


_BLIND_STRUCTURAL = BlindSpot(
    bounds_induced=True,
    cause=(
        "contains nested syntax, env carrier options or here-doc text this parser "
        "cannot resolve safely (for example an unknown env expansion or an "
        "unbalanced quote inside a $(...) on a here-doc line)"
    ),
    hint=(
        "split the unreadable compound into separate commands, or write prose or "
        "script text to a file instead"
    ),
)

#: One ``$'…'`` string: its body, with escaped characters (including an escaped
#: quote) kept inside it. Found in the raw text without a quote model, so a ``$'``
#: that is itself inside other quotes is found too; that over-reports, in the
#: refusing direction, and costs the same one-line rewrite.
_ANSI_C_STRING = re.compile(r"\$'((?:[^'\\]|\\.)*)'", re.DOTALL)
_ANSI_C_ESCAPE = re.compile(
    r"\\(x[0-9A-Fa-f]{1,2}|u[0-9A-Fa-f]{1,4}|U[0-9A-Fa-f]{1,8}|[0-7]{1,3}|c.|.)",
    re.DOTALL,
)
_ANSI_C_SIMPLE = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n",
    "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?",
}
#: What an escape may decode to and still leave the text readable as written, in
#: EVERY place the text can end up. That includes a script handed to another shell
#: (``bash -c``, ``ssh host``, ``eval``), where the decoded text is parsed again, so
#: the test is the nested shell's grammar, not what the character looks like.
#: MEASURED against bash, one escape between two words of a script handed to
#: ``bash -c``: bell, backspace, escape, form feed and vertical tab leave one word;
#: a tab separates two; a quote opens a quoted string; a backslash escapes the next
#: character; ``?`` is a glob. So only the first five are inert. Everything else is
#: built text, the tab included although it is the commonest escape in ordinary
#: commands: counting it cost 3 more refusals over the recorded commands.
_ANSI_C_INERT = frozenset({"\a", "\b", "\x1b", "\f", "\v"})
#: The value :func:`_decode_escape` stands in for an escape it could not decode: one
#: character outside :data:`_ANSI_C_INERT`, so it counts as built text.
_UNDECODABLE = "\x00"


def _ansi_c_char(escape: str) -> str:
    """The text bash puts where ``\\`` + *escape* stood, per the bash manual's
    "ANSI-C Quoting". An escape bash does not recognise keeps its backslash."""
    # A ``\\x`` or ``\\u`` with no digit after it (the regex hands over the bare
    # letter) is an escape bash does not recognise, so it keeps its backslash.
    head, digits = escape[0], escape[1:]
    if head == "x" and digits:
        return chr(int(digits, 16))
    if head in "uU" and digits:
        return chr(min(int(digits, 16), 0x10FFFF))
    if head in "01234567":
        return chr(int(escape, 8) & 0xFF)
    if head == "c" and len(escape) == 2:
        return _control_char(escape[1])
    return _ANSI_C_SIMPLE.get(head, "\\" + escape)


def _control_char(char: str) -> str:
    """What bash makes of ``\\c`` + *char*: one control character.

    bash masks the character's FIRST BYTE and passes any bytes after it through
    (MEASURED: ``\\cß`` is bytes 03 9f, ``\\cﬀ`` is 0f ac 80). Only the masked byte
    can matter to a verdict, so that is what this returns, always one character.
    bash upper-cases the byte first, which the mask makes irrelevant (it clears the
    case bit), so this does not: ``"ß".upper()`` is two characters, and reading it as
    one raised inside the parse.
    """
    if char == "?":
        return "\x7f"
    return chr(char.encode("utf-8", "surrogatepass")[0] & 0x1F)


def _decode_escape(escape: str) -> str:
    """:func:`_ansi_c_char`, made total. The ONE place an escape is decoded.

    NEVER RAISES, and that is load-bearing: this runs inside the parse and inside
    every guard's mention test, and a raise there reaches guards whose own
    parse-error path fails open (MEASURED in review twice: a bare hex escape, then a
    control escape on a non-ASCII character, each made a guard exit 1). An escape
    it cannot decode becomes :data:`_UNDECODABLE`, which counts as built text.
    """
    try:
        return _ansi_c_char(escape)
    except Exception:  # noqa: BLE001 — see above: unreadable counts as built
        return _UNDECODABLE


def _is_built(decoded: str) -> bool:
    """Whether one decoded escape is text the shell builds. An escape bash does not
    recognise keeps its backslash (MEASURED against bash: ``\\q``, a bare ``\\x``),
    so it is the literal text it is spelled with, and only a single decoded
    character outside :data:`_ANSI_C_INERT` counts."""
    return len(decoded) == 1 and decoded not in _ANSI_C_INERT

def has_built_escape(command: str) -> bool:
    """Whether ``command`` has a ``$'…'`` escape that decodes to text outside
    :data:`_ANSI_C_INERT` (see :data:`_BLIND_BUILT_ESCAPE`).

    Fails CLOSED: an escape the decoder cannot place is reported as built text, since
    declining to read it is not evidence that it is harmless.
    """
    try:
        return any(
            _is_built(_decode_escape(m.group(1)))
            for body in _ANSI_C_STRING.findall(command)
            for m in _ANSI_C_ESCAPE.finditer(body)
        )
    except Exception:  # noqa: BLE001 — see above: unreadable counts as built
        return True


#: A HERE-DOC BODY THE PARSER READS AS COMMANDS. :func:`parse_segments` has no
#: here-doc state, so it segments a body like command text. Anything in the body that
#: leaves the segmenter in an open state carries across the terminator line: an
#: unmatched backtick or ``$(`` in what reads as a redirect target, or an apostrophe
#: that opens a quote. The terminator and the commands after it then merge into one
#: segment, a guard searching the segments for its operation finds none, and the
#: shell runs it. The root cause is the missing body boundary, not the backtick.
#:
#: REPORTED, NOT MODELLED, for the reason :data:`_BLIND_CONTINUATION` is. Modelling
#: the boundary means the segmentation itself depends on where an opener was
#: detected, and a mis-detected opener can then HIDE a command that the plain parse
#: sees. Reporting can only ever add a blind spot. The detector is a check, not a
#: second parse (:func:`_heredoc_hidden_suffixes`), and it is FAIL-CLOSED BY OWNER
#: RULING: it does not emulate bash where it cannot prove the answer. Every ``<<``
#: :func:`parse_segments` reads outside quotes is an opener to it (a comment, an
#: arithmetic shift or text inside another body included: telling those apart is
#: emulation, and one opener too many only adds a blind spot). It reports when the
#: body's start or end is not provable (no terminator line, or a line that starts
#: with the delimiter and holds a ``)``, which ends the body inside a substitution),
#: when the delimiter word does not resolve with certainty (:func:`_heredoc_delimiter`),
#: when bash expands the body (an unquoted delimiter) and it holds a command
#: substitution or ``${``, and when the terminator's newline is not a point the parse
#: split on (the body carried the segmenter's state past it). It runs at every depth,
#: so a here-doc inside ``bash -c`` reaches the top level the way a depth bound does.
#:
#: A SUBSTITUTION SCRIPT IS READ IN THE TEXT IT WAS CUT FROM. The extractor ends a
#: ``$(`` at a ``)`` it cannot tell is body text, and quotes in a body flip the outer
#: segmenter, so the script the nested parse gets can stop inside a body, before the
#: terminator and whatever bash runs after it. The check therefore finds bodies in
#: the outermost text the script is a plain slice of, and a body ending past the cut
#: is reported. The one exemption, by owner ruling, is the structurally provable
#: message idiom: the opener first in its substitution after plain words, a quoted
#: delimiter, its terminator line exactly, then only blanks and the ``)`` closing the
#: substitution, so nothing else in it can run.
#:
#: ``bounds_induced`` is True because the consequence is the one a bound has: the
#: segments after the terminator are not what the shell runs, so none are returned,
#: and every consumer's bounds branch already handles that contract.
#:
#: ORDERED AFTER :func:`untokenizable`, unlike the other bounds-type causes. The
#: discard guard deliberately leaves ROOT-level untokenizable commands alone (its
#: measured cost of refusing them is written beside that branch), and here-doc prose
#: with an apostrophe is the commonest one. Reporting this cause first would
#: reclassify those commands to bounds-type and reverse that measured decision.
#: The deliberate residual: an untokenizable command whose body ALSO hides a suffix
#: keeps the untokenizable cause, and with it that guard's settled behaviour.
#:
#: That decision covers the ROOT text only. ``_BLIND_STRUCTURAL`` (nested
#: extractions that cannot be tokenized) is ordered BEFORE untokenizable, and the
#: substitution scan reads here-doc body lines as segments, so a ``$(…)`` with an
#: apostrophe on a body line is reported as structural and refused when the command
#: also mentions git. That reversal is accepted for that shape and named in
#: docs/reference/shell-parse-completeness.md.
#:
#: COST, measured over 138,216 recorded unique commands on one install (the 15,488
#: that contain ``<<``, so every command the check can touch). 101 commands (0.073%)
#: report this blind spot. 71 are carried-state reports an earlier, emulating version
#: also made (at the top level an exact bash oracle, which parses the command with the
#: suffix replaced by a marker and runs nothing, confirms every one of the 77
#: carried-state fires there); the other 2 it made are the message idiom, where
#: every statement bash runs is a segment of the parse. 30 are new, none changing
#: another cause: 17 bodies bash expands that hold a command substitution, 5
#: unterminated bodies, 4 lines that may end a body inside a substitution, 3 words
#: that do not resolve or cannot be delimited and 1 opener line whose quote spans
#: lines. 9 of the 30 (0.007%) mention an operation a guard's bounds branch refuses
#: on: an upper bound on new refusals, which the fail-closed ruling accepts. An opener
#: with no newline after its word is no body at all, and bash reads the rest of that
#: line as the segmenter does, so it is not reported for that alone
#: (``echo $((1<<2)) x`` once was). No ``git commit`` or ``gh`` message written with the quoted
#: ``"$(cat <<'EOF'`` idiom is reported. A bash-oracle fuzz of 65,591 generated
#: commands (36,096 where bash runs the gated command, after a body, inside a
#: substitution after a body, or expanded inside one), built from quoted ``<<``
#: decoys, ``#`` that is no comment, ``((`` in bodies and backticks, ``X)`` decoy
#: lines, unterminated bodies, words closed by an enclosing backtick, delimiter lines
#: that end a body inside a substitution, bodies the extractor cuts, the message idiom
#: and every delimiter spelling here, found 2 commands the parse neither shows nor
#: reports, both from one class this check does not own: an apostrophe in a ``#``
#: comment, which the segmenter reads as a quote with no here-doc involved at all. The
#: same fuzz on the version before this reading found 123 in 3,730. The scan is
#: linear (a sorted index of ``)`` lines with a range-maximum table, built once per
#: text); at :data:`MAX_COMMAND_CHARS` on adversarial shapes it adds at most 0.11 s to
#: :func:`analyze_checked`.
_BLIND_HEREDOC_BODY = BlindSpot(
    bounds_induced=True,
    cause="has a here-doc body that changes how the lines after its terminator are read",
    hint=(
        "write the body with an editor tool, then run the commands after it as "
        "their own step"
    ),
)

def _heredoc_delimiter(word: str) -> tuple[str, bool] | None:
    """bash's delimiter for a here-doc ``word``, and whether any part of it is quoted
    (a quoted delimiter's body is not expanded); None where this is not certain.

    bash applies quote removal to the word and nothing else, per the manual's "Here
    Documents" (no parameter, command or arithmetic expansion, no globbing, no brace
    expansion). MEASURED against bash 5.2, which prints the delimiter it chose in
    ``declare -f``: a backslash outside quotes is removed and keeps the next character
    (``E\\OF`` is ``EOF``); single quotes keep everything, a backslash included
    (``'E\\nF'``); inside double quotes a backslash is removed only before ``$``,
    backtick, ``"`` or ``\\`` (``"E\\OF"`` stays ``E\\OF``); ``$"…"`` reads as
    ``"…"``; ``$'…'`` is decoded as ANSI-C quoting (``$'E\\x4fF'`` is ``EOF``), so
    an empty ``$''`` is nothing (``E$''OF`` is ``EOF``).

    FAILS CLOSED, returning None, on what it does not resolve exactly: any other
    ``$`` (bash keeps it literally, but its body is then expanded), a backtick, a
    backslash inside ``$'…'`` (the ANSI-C decoder is not repeated here), a newline,
    and an unterminated quote. The caller reports those.
    """
    out: list[str] = []
    quoted = False
    i, n = 0, len(word)
    while i < n:
        c = word[i]
        if c in "\n`":
            return None
        if c == "\\":
            if i + 1 >= n or word[i + 1] == "\n":
                return None
            out.append(word[i + 1])
            quoted = True
            i += 2
            continue
        if c == "$":
            following = word[i + 1 : i + 2]
            if following == '"':
                i += 1  # ``$"…"`` reads as ``"…"``
                continue
            if following != "'":
                return None
            close = word.find("'", i + 2)
            if close < 0 or "\\" in word[i + 2 : close] or "\n" in word[i + 2 : close]:
                return None
            out.append(word[i + 2 : close])
            quoted = True
            i = close + 1
            continue
        if c == "'":
            close = word.find("'", i + 1)
            if close < 0 or "\n" in word[i + 1 : close]:
                return None
            out.append(word[i + 1 : close])
            quoted = True
            i = close + 1
            continue
        if c == '"':
            j = i + 1
            while j < n and word[j] != '"':
                ch = word[j]
                if ch in "$`\n":
                    return None
                if ch == "\\" and j + 1 < n and word[j + 1] in '$`"\\':
                    out.append(word[j + 1])
                    j += 2
                    continue
                out.append(ch)
                j += 1
            if j >= n:
                return None
            quoted = True
            i = j + 1
            continue
        out.append(c)
        i += 1
    return "".join(out), quoted


#: What bash expands in the body of a here-doc whose delimiter is unquoted: a command
#: substitution (``$(`` or a backtick) runs a command, and ``${`` is reported too by
#: owner ruling, since its operators nest text bash expands.
_HEREDOC_EXPANSION = re.compile(r"\$[({]|`")


#: After a here-doc's terminator line, nothing but blanks and the ``)`` closing the
#: substitution that holds it. See the exemption in :func:`_heredoc_hidden_suffixes`.
_CLOSES_SUBSTITUTION = re.compile(r"[ \t\n]*\)")
#: What may come before the opener in a substitution for the exemption to apply:
#: plain words only, so nothing (a subshell, a quote, another substitution) is open
#: and the ``)`` after the body can only be the one closing the substitution.
_SIMPLE_WORDS = re.compile(r"[ \t]*(?:[A-Za-z0-9_./=+:@%,-]+[ \t]+)*")


class _HeredocLines:
    """The line index the here-doc check reads a text through, built on first use and
    then shared: every substitution script cut from one segment is checked against the
    SAME segment text (its ``origin``), so the index is built once per segment, never
    once per script."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.built = False

    def build(self) -> _HeredocLines:
        if self.built:
            return self
        text = self.text
        self.lines = text.split("\n")
        self.ends: list[int] = []
        pos = -1
        for line in self.lines:
            pos += len(line) + 1
            self.ends.append(pos)  # the line's newline; len(text) for the last line
        # Exact lines for ``<<`` and TAB-stripped lines for ``<<-``, separately, so a
        # lookup is one bisect with nothing filtered after it: a single mixed index
        # went quadratic on alternating ``<<-`` and TAB lines.
        self.exact: dict[str, list[int]] = {}
        self.tabbed: dict[str, list[int]] = {}
        # Lines holding a ``)``, sorted, so "a line starting with D that holds a ``)``"
        # is a prefix range found by two bisects (see :meth:`ends_inside_substitution`).
        paren: list[tuple[str, int]] = []
        paren_tabbed: list[tuple[str, int]] = []
        for k, line in enumerate(self.lines):
            stripped = line.lstrip("\t")
            self.exact.setdefault(line, []).append(k)
            self.tabbed.setdefault(stripped, []).append(k)
            if ")" in line:
                paren.append((line, k))
                paren_tabbed.append((stripped, k))
        paren.sort()
        paren_tabbed.sort()
        self.paren = [line for line, _ in paren]
        self.paren_tabbed = [line for line, _ in paren_tabbed]
        self.paren_rows = [k for _, k in paren]
        self.paren_tabbed_rows = [k for _, k in paren_tabbed]
        self.paren_max: dict[bool, list[list[int]]] = {}
        self.marks = [m.start() for m in _HEREDOC_EXPANSION.finditer(text)]
        self.last = len(text.rstrip(" \t\r\n)")) - 1  # the last character that can run
        self.built = True
        return self

    def first_after(self, delim: str, tabs: bool, row: int) -> int | None:
        rows = (self.tabbed if tabs else self.exact).get(delim)
        if not rows:
            return None
        i = _bisect_right(rows, row)
        return rows[i] if i < len(rows) else None

    def ends_inside_substitution(self, delim: str, tabs: bool, row: int) -> bool:
        """Whether some line after ``row`` starts with ``delim`` (after TABs for
        ``<<-``), is not exactly it, and holds a ``)``. MEASURED, bash 5.2: inside
        ``$(…)`` or ``<(…)`` such a line ends the body (``EOF x)``, ``EOF\\tx)``,
        ``EOFx)``), and what follows the delimiter on it runs. Not only before the
        terminator: over-reporting is the safe direction.

        The lines holding a ``)`` are sorted, so those starting with ``delim`` are one
        range (two bisects), the line equal to it sorts first within it, and the latest
        row in what is left is a range-maximum lookup."""
        lines = self.paren_tabbed if tabs else self.paren
        k = len(delim)
        first = _bisect_left(lines, delim, key=lambda s: s[:k])
        end = _bisect_right(lines, delim, key=lambda s: s[:k])
        start = _bisect_right(lines, delim, first, end)  # past the line equal to it
        return start < end and self._latest(tabs, start, end) > row

    def _latest(self, tabs: bool, lo: int, hi: int) -> int:
        """The largest row among sorted ``)`` lines ``lo..hi-1``: a sparse table,
        built on first use (O(L log L)), then two lookups per query."""
        table = self.paren_max.get(tabs)
        if table is None:
            table = [self.paren_tabbed_rows if tabs else self.paren_rows]
            width = 1
            while 2 * width <= len(table[0]):
                prev = table[-1]
                table.append([max(prev[i], prev[i + width]) for i in range(len(prev) - width)])
                width *= 2
            self.paren_max[tabs] = table
        level = (hi - lo).bit_length() - 1
        return max(table[level][lo], table[level][hi - (1 << level)])


def _heredoc_hidden_suffixes(
    text: str,
    splits: list[int],
    openers: list[int],
    origin: tuple[_HeredocLines, int] | None = None,
    in_substitution: bool = False,
    _inert: list[bool] | None = None,
    _bodies: list[tuple[int, int, int]] | None = None,
) -> list[tuple[int, str, int]]:
    """``(opener, why, at)`` for each here-doc in ``text`` whose body the parse cannot
    be trusted past. ``splits`` and ``openers`` come from the parse of ``text`` itself
    (:func:`parse_segments`): every ``<<`` it reads outside quotes, whether or not bash
    would call it an opener.

    ``origin`` is ``(lines, base)`` when ``text`` is a substitution script cut from a
    longer text (``lines.text[base:base + len(text)] == text``). Bodies are then found
    in that ORIGINAL text, because the cut can fall inside a body: the extractor ends a
    ``$(`` at a ``)`` it cannot tell is body text. A body whose terminator lies past
    the cut is ``"cut"``: the script the parse read is not what bash runs, unless the
    exemption below proves nothing else runs.

    FAIL-CLOSED BY OWNER RULING: where the body's end is not provable without
    emulating bash, report. Each report but ``"cut"`` needs something runnable after
    the opener's line (anything but blanks and ``)``). ``why`` is one of:

    * ``"start"``: the opener line's first newline is not a split point, so the parse
      and bash may disagree on where the body begins.
    * ``"delimiter"``: :func:`_heredoc_delimiter` could not resolve the word, or the
      word could not be delimited at all (none, one holding a backtick or newline,
      or none followed by a newline). Then ``at`` is where bash may end the word,
      and anything runnable after it counts, a lone backtick excepted.
    * ``"ambiguous"``: a line starts with the delimiter, is not exactly it, and holds
      a ``)``. bash ends the body there inside a substitution, and proving that
      context is emulation (:meth:`_HeredocLines.ends_inside_substitution`).
    * ``"unterminated"``: no later line is the delimiter (leading TABs stripped for
      ``<<-`` only). The body may end anywhere: at the end of a backtick, say.
    * ``"expands"``: the delimiter is unquoted, so bash expands the body, and the body
      holds :data:`_HEREDOC_EXPANSION`.
    * ``"carried"``: the terminator's newline is not a split point, so the body left
      the segmenter open across it.
    * ``"cut"``: the terminator lies past the end of ``text`` (see ``origin``). A
      terminator followed by anything but the closing ``)`` is reported: bash runs
      it inside the substitution, and the parse never saw it.

    THE EXEMPTION, by owner ruling, for a substitution body (``in_substitution``)
    where nothing else can run, whether the extractor cut it short or ran past its
    end: the opener is the first in ``text`` and only plain words precede it (so no
    subshell, quote or other substitution is open, and the next ``)`` can only close
    this substitution), the delimiter is quoted (the body is inert), the terminator
    line is the delimiter exactly, and after it come only blanks and then a ``)``.
    That is the ``"$(cat <<'EOF'`` … ``EOF`` newline ``)"`` message idiom. Nothing
    in ``text`` after it belongs to the substitution, so the check stops there.

    After a ``"cut"`` the rest of ``text`` is that body, so no later opener in it is
    one. Several openers on one line take their bodies in order, each after the
    previous one's terminator. After any report but ``"expands"`` and ``"carried"``
    the rest of that line's bodies are unknown, and the first report covers them.

    MEASURED, the runnable-suffix test matters: the plain "anything after it" test
    fired on 93 real commands at depth 1 and on none was anything hidden, since a
    ``"$(cat <<'EOF'`` body with an apostrophe hands the nested parse a script ending
    ``EOF`` newline ``)``, and a closing paren runs nothing.

    ``_bodies``, when passed, receives ``(opener, start, end)`` in ``text`` for each body
    whose terminator this check found. That is only as good as the openers, which
    come from the legacy scan; ``_trusted_bodies`` keeps the ones bash agrees are real.

    LINEAR, deliberately: the index is built once per text, and each opener costs a
    constant number of bisects. This runs on a hook path, where a hook killed by its
    timeout does not refuse.
    """
    if not openers:
        return []
    n = len(text)
    holder, base = origin if origin is not None else (_HeredocLines(text), 0)
    lines = holder.build()
    whole = lines.text
    split = set(splits)
    last = len(text.rstrip(" \t\r\n)")) - 1  # the last character of text that can run
    # The same, also discounting backticks: after a word cut short at a closing
    # backtick, a lone backtick runs nothing.
    last_run = len(text.rstrip(" \t\r\n)`")) - 1
    found: list[tuple[int, str, int]] = []
    unknown = len(lines.lines)
    group_newline = -1  # the newline the current line's bodies follow
    queued = -1  # the row the next body on that line starts after
    for opener in openers:
        j = opener + 2
        tabs = text[j : j + 1] == "-"
        if tabs:
            j += 1
        while j < n and text[j] in " \t":
            j += 1
        end = _redirect_target_end(text, j, n) if j < n and text[j] not in _TARGET_STOP else j
        # A word the scanner SWALLOWED is never skipped silently. The scanner reads a
        # backtick as the START of a substitution, so a word that runs into the
        # backtick CLOSING an enclosing one swallows the rest of the text
        # (``echo `cat <<EOF`; …``), where bash ends the word at that backtick and
        # runs what follows. So a backtick or newline inside the word, with anything
        # runnable after it, is reported, and so is a word that will not resolve
        # after running to the end of the text (an open quote or substitution).
        cut = min(
            (k for k in (text.find("`", j, end), text.find("\n", j, end)) if k >= 0),
            default=end,
        )
        if cut < end:
            if cut <= last_run:
                found.append((opener, "delimiter", cut))
            continue
        newline = text.find("\n", end)
        if end == j or newline < 0:
            # No word (bash refuses the line, or this is an arithmetic shift such as
            # ``$((1<<(2)))``), or no newline after it: no body follows, and bash
            # reads the rest of the line as the segmenter does (``echo $((1<<2)) x``).
            if end == n and _word_left_open(text[j:end]):
                found.append((opener, "delimiter", j))
            elif (
                _inert is not None and in_substitution and len(openers) == 1
                and end == n and end > j and _SIMPLE_WORDS.fullmatch(text, 0, opener)
            ):
                _inert.append(True)  # the entire extracted fragment has no body
            continue
        if newline != group_newline:
            group_newline = newline
            queued = _bisect_left(lines.ends, base + newline)
            if newline not in split:
                if base + newline < lines.last:
                    found.append((opener, "start", newline))
                queued = unknown
        start_row = queued
        if start_row >= unknown:
            continue  # an earlier body on this line already made the rest unknown
        start = lines.ends[start_row]  # in the original text
        # Something runnable after the body starts. In the ORIGINAL text where the end
        # of the body is unknown (it may lie past the cut), but in ``text`` alone for
        # a body with no terminator anywhere: inside a substitution that is a syntax
        # error to bash (MEASURED), and that is the shape a proven, excised message
        # body leaves behind, ``$(cat <<'EOF'`` newline ``)``.
        runnable_after = start < lines.last
        resolved = _heredoc_delimiter(text[j:end])
        if resolved is None:
            if runnable_after:
                found.append((opener, "delimiter", start - base))
            queued = unknown
            continue
        delim, quoted = resolved
        if lines.ends_inside_substitution(delim, tabs, start_row):
            if runnable_after:
                found.append((opener, "ambiguous", start - base))
            queued = unknown
            continue
        primary = lines.first_after(delim, tabs, start_row)
        if primary is None:
            if start - base < last:
                found.append((opener, "unterminated", start - base))
            queued = unknown
            continue
        terminator = lines.ends[primary]  # in the original text
        if _bodies is not None:
            _bodies.append((opener, start - base, terminator - base))  # in `text`
        if (
            in_substitution
            and quoted
            # The ONLY opener in this script: a second one on the line would take
            # its body from the lines after this terminator, so the `)` below is
            # data to bash and the substitution goes on running.
            and len(openers) == 1
            and _SIMPLE_WORDS.fullmatch(text, 0, opener)
            and _CLOSES_SUBSTITUTION.match(whole, terminator + 1)
        ):
            if _inert is not None:
                _inert.append(True)  # this fragment's only body is proven inert
            break  # the exemption: nothing else in this substitution runs
        if terminator - base > n:
            found.append((opener, "cut", start - base))
            break  # everything after this opener in text is its body
        if not quoted:
            m = _bisect_left(lines.marks, start)
            if m < len(lines.marks) and lines.marks[m] < terminator:
                found.append((opener, "expands", start - base))
        if terminator - base < last and terminator - base not in split:
            found.append((opener, "carried", terminator - base))
        queued = primary
    return found


def _heredoc_hides_suffix(command: str) -> bool:
    """Whether a here-doc body hides a suffix of ``command`` at any depth (the
    detector behind :data:`_BLIND_HEREDOC_BODY`, without its untokenizable
    precedence, and False when a size bound fired instead)."""
    if "<<" not in command:
        return False
    result = _analyze_bounded(command)
    return result.heredoc_incomplete and result.bound_reason is None


def rewrites_before_running(command: str) -> bool:
    """Whether the parse is withheld because the shell REWRITES the text before it
    runs it (a line continuation, or a built escape), or reads it differently from
    the parse (a here-doc body), rather than because the command hit a size bound.

    All are bounds-type blind spots, but only a size bound is measured at 0 real
    commands; these are ordinary input. A consumer that treats the two kinds
    differently (a note given per command, not once per session) asks this, so a
    new cause of the same kind is added here once instead of at every caller.
    """
    return (
        has_continuation(command)
        or has_built_escape(command)
        or has_bash53_substitution(command)
        or _heredoc_hides_suffix(command)
    )

def decode_ansi_c(text: str) -> str:
    """``text`` with every ``$'…'`` string replaced by what bash decodes it to.

    A DECISION VIEW for :func:`mention_views`, never a parse input: it tells a
    mention test which words the shell will assemble, and nothing else.
    """
    return _ANSI_C_STRING.sub(
        lambda m: _ANSI_C_ESCAPE.sub(lambda e: _decode_escape(e.group(1)), m.group(1)), text
    )


def mention_views(command: str) -> tuple[str, ...]:
    """The readings of ``command`` a guard's MENTION test must search.

    A test for a verb in the raw text cannot see a verb the SHELL assembles from
    pieces — quote removal, backslash removal, and line joining all run before the
    word exists. When an early exit read the raw text, a command whose verb was
    assembled that way never reached the parse, although the parse resolves it.

    Returns the raw command, then the form with continuations folded, then that form
    with quotes and backslashes removed, then the folded form with every ``$'…'``
    string decoded and quotes and backslashes removed (duplicates dropped). WIDEN-ONLY: the raw text
    is always the first reading, so any pattern that matched before still matches.
    For a MENTION test or token extraction, and nothing else; never parse it. Test a
    mention with :func:`mentions`, which searches each reading separately.
    """
    folded = fold_continuations(command)
    stripped = _strip_quoting(folded)
    decoded = _strip_quoting(decode_ansi_c(folded))
    return tuple(dict.fromkeys((command, folded, stripped, decoded)))


def _strip_quoting(text: str) -> str:
    return text.replace('"', "").replace("'", "").replace("\\", "")


def mentions(command: str, *patterns: re.Pattern[str] | str) -> bool:
    """Whether ONE reading of ``command`` matches every pattern (see :func:`mention_views`).

    A ``str`` pattern is a substring test; a compiled pattern is searched.

    Each reading is searched on its own, and every pattern must match in the same
    one. The readings are alternatives, not consecutive text: a pattern spanning two
    of them, or two patterns satisfied by different ones, describe text the shell
    never assembles. MEASURED in review: a two-word pattern run over the readings
    joined into one string matched the last word of one reading and the first word of
    the next, and refused a command that removes nothing.
    """
    return any(
        all((p in view) if isinstance(p, str) else bool(p.search(view)) for p in patterns)
        for view in mention_views(command)
    )


def may_build_words(command: str) -> bool:
    """Whether some word of ``command`` might not be the characters it spells.

    A cheap SUPERSET of what :func:`_word_is_literal` rejects in any token of the
    command: an expansion mark, a brace, or a word longer than it will read. For an
    early exit that must let every command whose git subcommand could be built reach
    :func:`unresolved_verb_programs`. It is derived from the same constants that
    function reads, so a construct added there is seen here without a second list.
    MEASURED in review: an early exit that listed ``$`` and a backtick by hand missed
    brace expansion, so the parse never looked at such a subcommand.
    """
    return (
        len(command) > _MAX_VERB_WORD_CHARS
        or "{" in command
        or any(mark in command for mark in _EXPANSION_MARKS)
    )


_STRUCTURAL_DISPATCHERS = (
    ("git", re.compile(r"\bgit\b")),
    ("gh", re.compile(r"\bgh\b")),
)


def locale_candidates(segment: Segment) -> frozenset[str]:
    """The programs ``segment`` may run that only its ``$"..."`` reading names.

    :attr:`Segment.locale_program` when set, plus each dispatcher in
    ``_STRUCTURAL_DISPATCHERS`` that :attr:`Segment.locale_script` mentions. The
    script is mention-scanned, never parsed: the result can only ADD a refusal, for
    a guard to intersect with its own gated programs. Empty for every segment with
    no locale quoting in the words that choose its program or script.
    """
    found = {segment.locale_program} if segment.locale_program else set()
    if segment.locale_script:
        found.update(
            program
            for program, pattern in _STRUCTURAL_DISPATCHERS
            if mentions(segment.locale_script, pattern)
        )
    return frozenset(found)


def unresolved_verb_programs(command: str) -> frozenset[str]:
    """The programs whose operation is unresolved, plus structural candidates.

    For a consumer whose segments :func:`analyze_checked` withheld. A bounds-type
    blind spot returns no segments, and with them the one per-segment fact the push
    guard refuses on by itself: a dispatcher (``git``, ``gh``) whose verb the shell
    builds, so the guard cannot tell which operation runs. Withholding it turned a
    refusal into an allow — see :func:`analyze_checked`.

    The ONE per-segment fact recovered from a withheld parse, deliberately. It can
    only ADD a refusal. Recovering the others (snapshot targets, rewind warnings,
    advisory targets) meant re-modelling the join, and review found a new defect in
    that modelling each round; those consumers refuse or give a short note instead.
    Reads the command as written and with continuations folded, and returns the
    union. A structural candidate means only that a Git or GitHub operation may run;
    it does not establish execution or recover operation details. A reading that
    trips a length or depth bound contributes nothing, and the caller's own bounds
    branch has already refused. Complete heredoc readings still contribute
    refusal-only facts; they are not length/depth bounds.
    """
    programs: set[str] = set()
    for text in dict.fromkeys((command, fold_continuations(command))):
        result = _analyze_bounded(text)
        if result.bound_reason:
            continue
        programs.update(
            _basename(segment.argv[0])
            for segment in result.segments
            if _dispatcher_verb_unresolved(segment)
        )
        # A locale-quoted program word, or a shell script in that quoting, leaves
        # the operation just as unestablished.
        for segment in result.segments:
            programs.update(locale_candidates(segment))
        if result.structural_incomplete:
            for program, pattern in _STRUCTURAL_DISPATCHERS:
                if mentions(result.decision_text, pattern):
                    programs.add(program)
    return frozenset(programs)


#: THE OTHER HALF OF VERB POSITION IS DELIBERATELY NOT REPORTED, and the reason is
#: measurement rather than oversight. When the PROGRAM ITSELF is built by the shell
#: (``$PY x.py``, ``$SSH host …``), nothing about the segment is established — not
#: the operation, not even which executable performs it. :attr:`Segment.verb_unresolved`
#: records it, because it is true; :func:`analyze_checked` stays quiet about it,
#: because reporting it does not pay.
#:
#: MEASURED end to end — parse diff over 129,179 unique real commands harvested from
#: this install's transcripts, then the actual guards run over every candidate in
#: both trees, counting VERDICT changes rather than parse changes:
#:
#:     dispatcher verb unreadable   14 commands   13 push + 10 commit allow->refuse
#:     program name unreadable   1,845 commands  203 push + 206 commit allow->refuse,
#:                                                 5 path blocks, and ONE block->allow
#:
#: The last cell is the decisive one. `protected_paths_guard` answers a non-bounds
#: blind spot by REPLACING its precise segment scan with a substring fallback that
#: its own comment calls strictly weaker — so a newly-reported blind spot on a
#: command it used to refuse turned that refusal into an allow. That is a defect in
#: the guard rather than in this rule (any new non-bounds cause trips it, and it is
#: filed separately), but it means reporting a cause with this volume moves verdicts
#: in the fail-open direction, which is not a trade a security fix gets to make. The
#: 200-odd extra prompts alone would also put the change an order of magnitude past
#: the cost the narrow rule pays.
#:
#: (That guard defect has since been fixed: `protected_paths_guard` now runs its
#: substring fallback in ADDITION to the segment scan, so a new non-bounds cause can
#: only add a refusal there. The volume argument above is unchanged by that.)
#:
#: The residual that leaves, stated so it is not mistaken for coverage: a command
#: that names its program with a variable is read exactly as it is today, whether or
#: not it spells the operation. Closing it needs a way to tell such a command apart
#: from the 1,845 — an interpreter or a remote shell held in a variable is ordinary
#: work here — which this rule does not have, and guessing at one is how a net
#: becomes an outage.

#: Every blind spot this module can report. Exported so a test can enforce the
#: invariant `refuse ⟹ bounds_induced` over the WHOLE domain rather than over the
#: examples a test author happened to think of.
#:
#: Deliberately NOT enforced here by an `assert` or an import-time raise. An assert
#: vanishes under `python -O`, and a guard that raises during import exits non-zero —
#: which the hook contract reads as NON-BLOCKING, so the invariant check would itself
#: become a fail-open. The enforcement point for an invariant is a test, which fails
#: loudly at the one moment nothing is at stake.
_ALL_BLIND_SPOTS = (
    _BLIND_UNTOKENIZABLE,
    _BLIND_OVER_NESTED,
    _BLIND_OVER_LONG,
    _BLIND_UNRESOLVED_VERB,
    _BLIND_UNCLASSIFIED_OPTION,
    _BLIND_LOCALE_PROGRAM,
    _BLIND_LOCALE_SCRIPT,
    _BLIND_CONTINUATION,
    _BLIND_BUILT_ESCAPE,
    _BLIND_BASH53_SUBSTITUTION,
    _BLIND_STRUCTURAL,
    _BLIND_HEREDOC_BODY,
)


def over_nested(command: str) -> bool:
    """True when :func:`analyze` stopped descending before it ran out of command.

    The companion to :func:`untokenizable`, and it exists for the identical reason:
    ``analyze`` cannot otherwise report its own blind spot. A truncated parse and a
    clean one are indistinguishable in its return value, so a caller that reads "no
    gated segment found" as "no gated command present" fails OPEN — here by
    concluding a deeply-buried ``rm`` is not there, when the parser simply stopped
    looking.

    Bounding the recursion WITHOUT this signal would trade one fail-open for a worse
    one: today an over-deep command runs the guard out of clock, which is at least
    loud; a silent cap would have it return a confident, wrong all-clear.

    THE ANSWER COMES FROM THE PARSE ITSELF, never from a second opinion about it. An
    earlier revision of this function was a hand-written depth counter that predicted
    what ``analyze`` would do — and two shapes DEFEATED it, both measured: parens
    inside a double-quoted string, and ``$(( … ))`` arithmetic, each of which
    depressed the counter below the real depth while ``analyze`` truncated anyway. A
    hidden ``rm -rf`` was then invisible to the parse AND unreported by the probe,
    which is precisely the silent all-clear this signal exists to prevent. Two
    parsers means two answers, and the gap between them is the vulnerability; see
    :func:`_analyze_bounded`, which is the only thing that can answer this exactly.

    Reports the DEPTH bound specifically. A command refused for LENGTH is a different
    blind spot with a different remedy; ask :func:`analyze_checked` for either.
    """
    return _analyze_bounded(command).bound_reason == "depth"


def analyze_checked(command: str, *, _policy=None) -> tuple[list[Segment], BlindSpot | None]:
    """:func:`analyze`, plus the single question a guard must ask: am I blind here?

    Returns ``(segments, blind_spot)``. ``blind_spot`` is None when neither of the
    blind spots this module CAN detect fired, and otherwise says which did, in the two
    halves a guard needs to write a message.

    That is deliberately weaker than "the parse was complete", and the difference
    matters because five guards now hang their fail-closed decision on it. MEASURED,
    each returning no ``rm`` segment AND ``blind_spot`` None: ``eval "rm -rf …"``
    and process substitution ``cat <(rm -rf …)``. Those forms
    are not parsed and cannot be reported — the module does not know it missed them.
    Pre-existing, documented at :func:`_substitutions`, and not a promise this
    function can make.

    ONE call for every consumer that fails closed on an unreadable command — not one
    call per probe. A blind spot discovered later is then wired in HERE, once, rather
    than in each guard that has to remember it; "every call site must remember" is
    the shape that has repeatedly shipped guards importing a probe they never
    consult. It is also strictly CHEAPER than what the guards did before: one parse,
    where they previously ran a separate tokenize probe and then parsed anyway.

    A BOUNDED PARSE RETURNS NO SEGMENTS. Not the ones it managed to reach — none.
    This is the single most load-bearing line in the module, so it gets the reason:
    a partial segment list is "found something AND stopped looking", and every guard
    here decides by SEARCHING that list, treating "not found" as "not present". A
    partial list therefore turns a bound into a fail-open at an index the author of
    the command chooses. MEASURED, base vs a version that returned partial segments:

        git commit -m ok && <9-deep git commit --no-verify>   BLOCK -> ALLOW
        git push origin feature && <9-deep git push +main>    BLOCK -> ask

    Both are decoys — one visible benign operation filling the list so the not-found
    branch, where the blind-spot net lives, is never reached. Returning nothing makes
    "not found" trustworthy again, which is what every consumer already assumed, and
    fixes both without a line of per-consumer logic. The length bound always worked
    this way ("a prefix of a shell command is not a partial answer"); the depth bound
    did not, and the whole defect class lived in that inconsistency.

    Order is deliberate, and it is NOT the order this function first shipped with.
    Both bounds outrank :func:`untokenizable`, because a consumer restoring what a
    bound took away asks ``bounds_induced`` — so reporting the untokenizable cause for
    a command that is ALSO over a bound hands that consumer the one answer it is
    documented to ignore. MEASURED: appending a trailing ``# don't`` to a nested
    command flipped three guards from BLOCK to ALLOW, because an apostrophe in a
    comment is valid shell that shlex cannot tokenize. Reversing the order costs
    2 of 45,956 real commands a reclassification and no change of verdict.

    Continuation and built-escape diagnostics follow the bounds. Structural
    incompleteness follows those two and precedes root tokenization, so the legacy
    non-bounds result remains intact unless a nested source could not be tokenized.
    Every withholding cause has ``bounds_induced`` set: a consumer that trusts the
    returned segments must not receive a partial list.

    An unproven comment or substitution boundary (:func:`_segment_unproven`) ranks
    below all of these: it reports the structural cause only where nothing else, or
    only an unresolved verb, would be reported, so it adds refusals without moving
    any existing one.

    Structural incompleteness is retained independently of the selected diagnostic.
    A higher-priority bound, continuation, or built escape can win the message while
    recovery still needs the fact to add refusal-only Git/GitHub candidates.

    :data:`_BLIND_HEREDOC_BODY` is the one bounds-type cause ordered AFTER
    :func:`untokenizable`, and BEFORE the unresolved-verb causes. Here the precedence
    runs the other way on purpose: the discard guard's exemption for untokenizable
    commands is a measured decision, and here-doc prose with an apostrophe is the
    commonest untokenizable command, so reporting this cause first would reverse that
    decision for every such command. The reasoning and the residual it leaves are
    written beside the blind spot.

    WITHHOLDING SEGMENTS ALSO WITHHOLDS THE FACTS ON THEM, which is how an earlier
    revision of this docstring came to claim the placement "never removes" a refusal
    and was wrong. The push guard refused `git $V …` from the unresolved-verb flag on
    the SEGMENT; a continuation elsewhere in the same command returned no segments,
    and the refusal went with them. A consumer that acts on a per-segment fact must
    therefore either recover it or refuse when the segments are withheld.
    :func:`unresolved_verb_programs` recovers the push guard's, which can only add a
    refusal. The others refuse on the blind spot itself or give a short text note:
    recovering them meant re-modelling the join, which is what this blind spot exists
    not to do, and review found a new defect in that modelling each round.

    :data:`_BLIND_UNRESOLVED_VERB` is reported LAST, which means it is reported only
    where this function previously returned None. That is a property worth stating
    rather than a rank: every command that already had a blind spot keeps the exact
    cause and hint it had, so the rule can only add net coverage and can never
    reword or re-rank an existing refusal. It also makes the change measurable — the
    flips it causes are exactly the commands moving from "clean parse" to "blind",
    with nothing else shifting underneath them. :data:`_BLIND_LOCALE_PROGRAM` and
    :data:`_BLIND_LOCALE_SCRIPT` sit below it, on the same reasoning.
    """
    result = _analyze_bounded(command, _policy=_policy)
    if result.diagnostic is not None and result.diagnostic.bounds_induced:
        return [], result.diagnostic
    return result.segments, result.diagnostic


def analyze_policy(command: str) -> tuple[list[PolicySegment], BlindSpot | None]:
    """Occurrence/redirect/wrapper facts, withholding every fact on a blind scan.

    Redirects belong to their calling shell, before that command's wrappers.
    Nested shell bodies inherit wrapper context; argument substitutions do not.
    Positions are hierarchical source-group boundaries, including empty argv.
    The ordinary Segment type, values and cardinality remain unchanged.
    """
    records: list[PolicySegment] = []
    _, blind = analyze_checked(command, _policy=records)
    return ([], blind) if blind else (sorted(records, key=lambda s: s.position), None)


#: Ubuntu 26.04 keeps GNU coreutils and classic sudo beside their replacements, under
#: other names, and every rule keyed on the usual name has to see them. `gnu<tool>` is a
#: program from the `gnu-coreutils` package. The list is that package's file list (105,
#: including the one in sbin), not a pattern, so `gnuplot` stays itself.
_GNU_COREUTILS = frozenset("""
    [ arch b2sum base32 base64 basename basenc cat chcon chgrp chmod chown chroot cksum comm
    cp csplit cut date dd df dir dircolors dirname du echo env expand expr factor false
    fmt fold groups head hostid id install join link ln logname ls md5sum mkdir mkfifo
    mknod mktemp mv nice nl nohup nproc numfmt od paste pathchk pinky pr printenv
    printf ptx pwd readlink realpath rm rmdir runcon seq sha1sum sha224sum sha256sum
    sha384sum sha512sum shred shuf sleep sort split stat stdbuf stty sum sync tac tail
    tee test timeout touch tr true truncate tsort tty uname unexpand uniq unlink users
    vdir wc who whoami yes
""".split())  # noqa: SIM905 - the package's file list, one edit away from a re-measure
#: From `sudo-ws` and `sudo-rs`. Their other programs (`visudo.ws`, `sudoedit-rs`, ...)
#: run no command.
_RENAMED_TOOLS = {"sudo.ws": "sudo", "sudo-rs": "sudo", "su-rs": "su"}


def _basename(token: str) -> str:
    """Executable basename under its usual name: /usr/bin/git → git, ./foo → foo,
    gnurm → rm."""
    name = token.rsplit("/", 1)[-1]
    if name in _RENAMED_TOOLS:
        return _RENAMED_TOOLS[name]
    if name.startswith("gnu") and name[3:] in _GNU_COREUTILS:
        return name[3:]
    return name


def tool_name(token: str) -> str:
    """The name a guard should match this command word by. See `_basename`."""
    return _basename(token)


def _is_hatch_selector(token: str) -> bool:
    """True for a Hatch matrix selector — ``+py=3.12`` / ``-py=3.9``.

    The ``=`` is load-bearing: it separates a selector from an ordinary short
    option, whose value is a SEPARATE token this function must not walk past.

    KNOWN RESIDUAL, and it is a fail-open: a Hatch option that takes its value
    that way still ends the walk on the VALUE — MEASURED, ``hatch run -e prod
    test:pytest`` resolves its exe to ``prod`` and full_suite_guard exits 0.
    Closing it means modelling Hatch's option grammar, the open set this module
    refuses to enumerate (see ``_RUN_CARRIER_VALUE_FLAGS``), and Hatch is not
    installed here, so any table written now would be written from memory rather
    than measured. The uv tool-runners get the opaque-carrier treatment instead
    because full_suite_guard can recover THOSE; no such recovery exists for a
    segment that has already resolved onto a value. Narrower than the behaviour
    this PR replaces, where every ``hatch run`` was opaque and allowed.
    """
    return token[:1] in ("+", "-") and "=" in token[1:]


def _hatch_revealed(
    argv: list[str], start: int, via_tool: bool, is_hatch: bool
) -> tuple[int, bool] | None:
    """Return Hatch's carried command, removing its optional ``ENV:`` prefix.

    Hatch's first ``run`` argument may select an environment as
    ``ENV:COMMAND``.  That selector is not part of the executable.  The
    documented matrix selectors (``+name=value``) similarly precede the first
    command argument and must not become the resolved executable.
    """
    if start >= len(argv):
        return None
    if not is_hatch:
        return start, via_tool
    # Hatch's matrix selectors come in BOTH signs — `+py=3.12` includes an
    # environment, `-py=3.9` excludes one — and the sequence may be closed by
    # the option terminator before the command: `hatch run +py=3.12 -- test:pytest`.
    # Matching only `+` left both gaps. MEASURED on the pre-fix tree: that exact
    # documented form resolved its exe to `--`, and full_suite_guard exited 0 on
    # a whole-suite run. The `=` is what keeps this a closed set rather than a
    # guess at Hatch's option grammar: a selector always carries one, while
    # Hatch's own short options (`-e`, `-p`) never do and are left to the
    # caller's generic flag walk.
    while start < len(argv) and _is_hatch_selector(argv[start]):
        start += 1
    if start < len(argv) and argv[start] == "--":
        start += 1  # terminator AFTER the selectors, not only before them
    if start >= len(argv):
        return None
    env, separator, command = argv[start].partition(":")
    if separator:
        # Hatch defines the *first* colon as the environment separator.  Keep
        # the remainder intact: it belongs to the command token.
        argv[start] = command
    return start, via_tool


def _run_carrier_command_start(argv: list[str], i: int) -> tuple[int, bool] | None:
    """``(index, via_tool_run)`` for a ``<front-end> run …`` invocation, else None.

    ``argv[i]`` is the front-end (``uv``/``poetry``/…). Returns the index of the
    first token of the WRAPPED command only when the front-end's first bare word
    is the literal ``run``; any other subcommand (``uv pip install …``) returns
    None so the front-end resolves as its own exe and NOTHING is skipped past.
    That asymmetry is the safety property — see ``_RUN_CARRIERS``.

    The second element reports whether the subcommand was ``tool run`` (the
    ``uvx`` alias). The CALLER must not re-derive that from a fixed argv offset:
    this function first consumes the front-end's own value flags, so
    ``uv --directory /x tool run …`` puts ``tool run`` at argv[3:5], not argv[1:3].
    """
    j = i + 1
    while j < len(argv):  # the front-end's own flags, ahead of its subcommand
        t = argv[j]
        if t == "--":
            j += 1
            break
        if not t.startswith("-"):
            break
        j += 2 if (t in _RUN_CARRIER_VALUE_FLAGS and "=" not in t) else 1
    # `uv tool run` is a documented ALIAS for `uvx` — "uvx is provided as a
    # convenient alias for uv tool run, their behavior is identical" (uv help
    # tool run). Requiring a bare `run` left that spelling opaque, so
    # `uv tool run pytest` was allowed where `uvx pytest` was blocked. A literal
    # two-token sequence, not a grammar: closed set, nothing to keep up with.
    via_tool = False
    if argv[j : j + 2] == ["tool", "run"]:
        j += 2
        via_tool = True
    elif j < len(argv) and argv[j] == "run":
        j += 1
    else:
        return None
    is_hatch = _basename(argv[i]) == "hatch"
    while j < len(argv):  # `run`'s own flags, ahead of the wrapped command
        t = argv[j]
        if t == "--":
            return _hatch_revealed(argv, j + 1, via_tool, is_hatch)
        if not t.startswith("-"):
            return _hatch_revealed(argv, j, via_tool, is_hatch)
        j += 2 if (t in _RUN_CARRIER_VALUE_FLAGS and "=" not in t) else 1
    return None  # `uv run --flag` with no command after it


def _net_subshell_depth(src: str) -> int:
    """Parens this segment's SOURCE opens minus those it closes, outside quotes.

    Counted on the source text rather than on shlex tokens because tokens have
    already lost their quotes: in ``(echo "a)"; git push)`` the quoted ``a)``
    token looks exactly like a closer, cancels the opener, and the push is hidden
    again — MEASURED on the first, token-based version. Here a paren inside single
    quotes, double quotes, after a backslash, or inside a ``${...}`` expansion
    (``${v:-)}``, ``${v//[(]/}``) is text, not an operator. A ``$(...)``
    substitution opens and closes within itself, so it nets to zero.

    This count only decides how many subshells are CARRIED into later segments.
    It is not trusted to decide how many ``)`` a segment peels; see
    _strip_wrappers.
    """
    depth = 0
    brace = 0  # nesting of ${...}; only `${` nests, as in bash
    in_single = in_double = False
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if in_single:
            if c == "'":
                in_single = False
        elif c == "\\":
            i += 1  # the next character is literal, in or out of double quotes
        elif in_double:
            if c == '"':
                in_double = False
        elif c == "'":
            in_single = True
        elif c == '"':
            in_double = True
        elif c == "$" and i + 1 < n and src[i + 1] == "{":
            brace += 1
            i += 1
        elif brace:
            if c == "}":
                brace -= 1
        elif c == "#" and (i == 0 or src[i - 1] in " \t\n;&|("):
            # a comment runs to end of line; parens in it are text
            nl = src.find("\n", i)
            if nl < 0:
                break
            i = nl
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        i += 1
    return depth


def _wrapper_takes_assignment(wrapper: str, word: str, options_done: bool) -> bool:
    """Whether ``wrapper`` consumes ``word`` as an environment assignment.

    Only ``env`` and ``sudo`` take assignments; every other wrapper here executes
    a word containing ``=`` as its program (MEASURED in bash).

    MEASURED against GNU env 9.4 and sudo 1.9.15 with a stub per candidate
    program, reading which one ran:

    * ``env`` takes every word containing ``=`` — ``=x``, ``A.B=1``, even a path
      such as ``/opt/k=v/git`` — and ``--`` does not end that: ``env -- A=1 cmd``
      runs cmd.
    * ``sudo`` takes a word containing ``=`` unless it starts with ``=`` or ``/``:
      ``sudo /opt/k=v/git push`` RUNS that path and ``sudo =x cmd`` runs ``=x``.
      After ``--`` it takes none: ``sudo -- A=1 cmd`` runs ``A=1``.
    """
    if "=" not in word:
        return False
    if wrapper == "env":
        return True
    if wrapper == "sudo":
        # sudo tests the word it RECEIVES, after bash expanded it, and this word
        # is the one BEFORE expansion: `sudo ~/k=v/git` and `sudo $HOME/k=v/git`
        # reach sudo as absolute paths and run them, while `sudo $X=1 cmd` with
        # X=A reaches it as `A=1` and runs cmd (MEASURED). Which one an expansion
        # produces is not knowable here, so the shape decides: a leading `~`, or
        # an expansion in front of a `/`, is read as the path it almost always
        # is; an expansion with no `/` before the `=` as the assignment.
        if options_done or word[0] in "=/~":
            return False
        name = word.split("=", 1)[0]
        if "$" in name or "`" in name:
            return "/" not in name
        return True
    return False


_SUBSCRIPT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\[[^\]]*\]$")


def _is_prefix_assignment(tok: str) -> bool:
    """Whether a command-position word is a bash prefix assignment.

    ``NAME=value`` and ``NAME+=value``. The ``+=`` form was missing, so
    ``FOO+=1 git push`` resolved its command to ``FOO+=1`` and every guard saw
    no push at all — MEASURED, no decision from the push guard, including for a
    push onto the default branch. bash runs the command with the variable set.
    An ARRAY SUBSCRIPT (``a[0]=1 cmd``) is accepted too. bash prints "not a
    valid identifier" for it and then RUNS the command anyway — MEASURED, bash
    5.2. An earlier revision said the opposite: its probe piped the output through
    ``head -1``, which kept the error line and discarded the proof that the
    command ran.
    """
    if "=" not in tok:
        return False
    name = tok.split("=", 1)[0]
    if name.endswith("+"):
        name = name[:-1]
    return name.isidentifier() or bool(_SUBSCRIPT_NAME.match(name))


_POLICY_NEUTRAL_WRAPPERS = frozenset({
    "command", "builtin", "coreutils", "exec", "time", "timeout", "nice", "nohup", "stdbuf", "setsid", "chrt", "ionice", "xargs",
})


def _env_policy_context(option: str, value: str | None) -> tuple[tuple[str, str | None], ...]:
    if option in {"-C", "--chdir"}:
        return (("chdir", value),)
    if option.startswith("--chdir="):
        return (("chdir", option.partition("=")[2]),)
    if option.startswith("-C"):
        return (("chdir", option[2:]),)
    if option in {"-i", "--ignore-environment", "-0", "--null", "-u", "--unset"} or option.startswith(("--unset=", "-u")):
        return ()
    return (("unknown", None),)


def _env_split_string(text: str) -> list[str] | None:
    """GNU env -S grammar (coreutils manual 23.2.3), never shell evaluation.

    None means malformed or environment-dependent. Escaped dollars and single
    quotes are literal; an unescaped dollar cannot be resolved from source alone.
    """
    fields, word = [], []
    quote = ""
    started = False
    escapes = {"f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v",
               "#": "#", "$": "$", '"': '"', "'": "'", "\\": "\\"}
    i = 0
    while i < len(text):
        char = text[i]
        i += 1
        if char == "\\":
            if i == len(text):
                return None
            escaped = text[i]
            if quote == "'" and escaped not in {"'", "\\"}:
                word.append(char)
                started = True
                continue
            i += 1
            if escaped == "c":
                if quote:
                    return None
                break
            if escaped == "_":
                char = " "
                if quote == '"':
                    word.append(char)
                    started = True
                    continue
            elif escaped in escapes:
                word.append(escapes[escaped])
                started = True
                continue
            else:
                return None
        elif char in {"'", '"'}:
            if not quote:
                quote, started = char, True
                continue
            if quote == char:
                quote = ""
                continue
        elif char == "$" and quote != "'":
            return None
        elif char == "#" and not quote and not started:
            break
        if not quote and char in " \t\n\r\v\f":
            if started:
                fields.append("".join(word))
                word, started = [], False
        else:
            word.append(char)
            started = True
    if quote:
        return None
    if started:
        fields.append("".join(word))
    return fields


@dataclass
class _EnvSplitState:
    depth: int = 0
    used: int = 0
    unresolved: bool = False
    exhausted: bool = False


def _env_command(argv: list[str], i: int, state: _EnvSplitState, contexts) -> tuple[list[str], int]:
    """Consume env options/assignments; splice proven split fields into argv.

    The splice is argv, never shell source: metacharacters stay literal and the
    caller retains the original source occurrence, redirects and policy scope.
    """
    options = True
    while i < len(argv):
        token = argv[i]
        if options and token in {"--", "-"}:
            options = False
            i += 1
            # GNU env takes ONE lone `-` as -i exactly where option processing
            # ends, so after `--` the next `-` is still that operand: `env -- -
            # cmd` and `env -S '-- - cmd'` run cmd (MEASURED, GNU env 9.4). After
            # a lone `-`, or after an assignment, a `-` is the program.
            if argv[i - 1] == "--" and i < len(argv) and argv[i] == "-":
                i += 1
            continue
        if options and token.startswith("-"):
            consumed = 1
            option, sep, value = token.partition("=") if token.startswith("--") else (token, "", "")
            if not token.startswith("--"):
                j = 1
                while j < len(token) and token[j] in "iv":
                    j += 1
                if j == len(token):
                    i += 1
                    continue
                option, value = "-" + token[j], token[j + 1:]
                sep = bool(value)
                if option not in {"-u", "-C", "-S"}:
                    state.unresolved = True
                    return [], 0
            if option in {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}:
                if not sep:
                    if i + 1 == len(argv):
                        state.unresolved = True
                        return [], 0
                    value, consumed = argv[i + 1], 2
                if option in {"-S", "--split-string"}:
                    if state.depth + state.used >= MAX_SUBSTITUTION_DEPTH:
                        state.exhausted = True
                        return [], 0
                    state.used += 1
                    fields = _env_split_string(value)
                    if fields is None:
                        state.unresolved = True
                        return [], 0
                    argv = argv[:i] + fields + argv[i + consumed:]
                    continue  # split fields are env's options again
                if contexts is not None:
                    contexts.extend(_env_policy_context(token, value))
            elif option not in {"--ignore-environment", "--debug"} or sep:
                # Unknown option arity, early exits, null-output mode, and signal
                # options cannot establish a carried execution in this grammar.
                state.unresolved = True
                return [], 0
            i += consumed
            continue
        if "=" in token:
            options = False  # GNU stops getopt at the FIRST assignment
            if contexts is not None:
                contexts.append(("assignment", token))
            i += 1
            continue
        break
    return argv, i


def _strip_wrappers(argv: list[str], carried_open: int = 0, *, _contexts=None, _env=None) -> list[str]:
    """Drop leading shell command-position tokens, env-assignments (VAR=x), and
    wrapper commands (sudo/env/…) so the returned argv[0] is the ACTUAL executed
    command, and peel the matching subshell-close `)` off the revealed argv.

    Command-position tokens (`then`/`do`/`!`/`(`/`{` …) can wrap a command inside
    a control structure or subshell; a leading `(` may be GLUED to the command
    (`(git`). Reserved words are stripped UNCONDITIONALLY at the front so the real
    command is revealed through any control wrapper (`time ! git push`,
    `if git push; then …`, `until git push; do …` all resolve to `git push`). A
    leading `(` may nest (`( (cmd) )` spaced); its matching trailing `)` closers
    (as many as `(` openers consumed) are peeled off the operand(s) carrying the
    close.

    Accepted SAFE-DIRECTION residual: a reserved word that is genuinely a command
    NAME rather than a control keyword (`command if git push` — `command` runs an
    executable literally named `if`) is still stripped, so analyze() over-resolves
    to `git push` and the push gate fires on a push bash would not actually run.
    That is an OVER-gate (a spurious block of an exotic, near-never-typed form),
    never a MISS — the monotonic-safe direction. Modelling wrapper-vs-keyword
    precisely was tried (round-2 `wrapper_consumed`) and REMOVED: it turned the
    over-gate into a real false-negative (`time ! git push` → exe `!` → push gate
    MISS), which is the unsafe direction. #1457 round-3.

    Redirection syntax is deliberately NOT touched here: this resolver feeds
    flag/value parsers (`git_subcommand`, `gh_pr_subcommand`, `commit_skips_hooks`)
    and dropping a token would shift positions and let a value-flag swallow the
    real gated token (a fail-closed-gate bypass — #1457 round-2). A consumer that
    reads POSITIONALS skips redirections LOCALLY, inside its own walk and AFTER its
    own flag/value handling (full_suite_guard, protected_paths, destructive each do)
    — never as a pre-pass, which would recreate the same desync.

    Safe-direction / MONOTONIC for security: the arithmetic, command-position and
    `(` branches fire ONLY when argv[0] is `((`-prefixed / a control token /
    `(`-prefixed, so a normal command (argv[0] ∈ {git, gh, rm, …}) resolves to the
    same exe and the same argv and is returned byte-for-byte unchanged — the strip
    can REVEAL a hidden command but never hide a caught one. `((…))` is bash
    ARITHMETIC evaluation, which runs NO external command, so its outer segment
    resolves to nothing (a command hidden in a `$(…)` inside it still surfaces via
    analyze()'s separate substitution path).
    """
    argv = list(argv)  # local copy — we may rebind a glued `(token` / strip closers
    env_state = _env if _env is not None else _EnvSplitState()
    if argv and argv[0].startswith("(("):
        return []  # `((…))` arithmetic evaluation — no external command runs
    i = 0
    open_parens = 0
    via_uv_tool = False  # reached the command through `uvx` / `uv tool run`
    # Once a wrapper has been consumed, bash is no longer parsing the words
    # that follow: `nohup A=b/git push` runs the program `A=b/git`, it does not
    # assign A. So the PREFIX-assignment rule applies only before the first
    # wrapper (MEASURED: applying it after `nohup` resolved that command to
    # `push` and hid it). Assignment-taking wrappers (env, sudo) skip their own
    # `=`-words inside the wrapper loop below.
    after_wrapper = False
    opaque = False  # a uv tool-runner met an option of unknown arity
    while i < len(argv):
        tok = argv[i]
        if tok.startswith("("):  # subshell opener, bare `( git` or glued `(git`
            open_parens += 1
            if tok == "(":
                i += 1
            else:
                argv[i] = tok[1:]  # "(git" -> "git"; reprocess (token strictly shrinks)
            continue
        if tok in _CMD_POSITION_WORDS:
            i += 1  # reserved word / brace-group opener at command position
            continue
        if (
            not after_wrapper
            and "=" in tok
            and not tok.startswith("-")
            and _is_prefix_assignment(tok)
        ):
            if _contexts is not None:
                _contexts.append(("assignment", tok))
            i += 1  # leading VAR=value / VAR+=value assignment
            continue
        if _basename(tok) in _RUN_CARRIERS:
            found = _run_carrier_command_start(argv, i)
            if found is None:
                break  # not a `run` invocation — the front-end IS the command
            i, tool_run = found
            if _contexts is not None:
                _contexts.append(("opaque", None))
            via_uv_tool = via_uv_tool or tool_run
            continue
        spec = _WRAPPER_SPEC.get(_basename(tok))
        if spec is None:
            break
        # A bare `time` at command position is the bash KEYWORD, not a program:
        # bash keeps parsing a simple command after it, so `time A=1 git push`
        # (and `time -p …`, `time -- …`, `time time …`) assigns A and runs git —
        # MEASURED, bash 5.2. Only a `time` reached THROUGH a wrapper (`env time`,
        # `nohup time`) is the external program, which executes a `=`-word.
        # A `time` after a prefix assignment is also external in bash; resolving
        # it as the keyword there over-gates (reveals a command that does not
        # run), never hides one.
        if not (tok == "time" and not after_wrapper):
            after_wrapper = True
        if _basename(tok) == "uvx":
            via_uv_tool = True
        # `uvx` is the one wrapper whose CALLER can recover an unresolved
        # carrier: full_suite_guard keys its fallback scan on `exe == uvx`.
        # That makes staying opaque a real option here and only here — for
        # `env`/`timeout` an un-stripped segment is simply a hidden command,
        # which is the direction this resolver promises never to take.
        recoverable = _basename(tok) == "uvx"
        wrapper_at = i
        argflags, positional = spec
        wrapper_name = _basename(tok)
        if wrapper_name == "env":
            argv, i = _env_command(argv, i + 1, env_state, _contexts)
            continue
        if _contexts is not None and wrapper_name not in _POLICY_NEUTRAL_WRAPPERS | {"env"}:
            _contexts.append(("opaque", None))
        if _contexts is not None and wrapper_name == "xargs":
            # xargs appends words read from stdin, so the parsed argv is a prefix.
            _contexts.append(("appends", None))
        i += 1
        # `--` ends OPTION parsing only. It does not end the wrapper's positional
        # or assignment operands: `timeout -- 5 git push` still takes `5` as the
        # duration and `env -- A=1 git push` still assigns A — MEASURED, both run
        # git. Breaking out at `--` resolved those to `5` and `A=1`, hiding git.
        options_done = False
        # consume the wrapper's own value-flags and leading positional args
        while i < len(argv):
            t = argv[i]
            if t == "--" and not options_done:
                options_done = True
                i += 1
                continue
            if t.startswith("-") and not options_done:
                if t in argflags and "=" not in t:
                    i += 2  # flag + its separate value token
                elif recoverable and "=" not in t:
                    # An option this table does not list: its arity is unknown,
                    # so the next bare word may be its VALUE rather than the
                    # carried command. Resolving onto that value is the
                    # fail-OPEN reading — MEASURED, `uvx --directory /tmp
                    # pytest` resolved its exe to `tmp` and full_suite_guard
                    # exited 0 where `uvx pytest` exits 2. Enumerating uv's
                    # option grammar is the treadmill this module already
                    # refused once (see _RUN_CARRIER_VALUE_FLAGS); instead the
                    # walk STOPS and leaves the segment on `uvx`, where the
                    # caller's carrier scan can still reach the command.
                    opaque = True
                    break
                else:
                    i += 1
                continue
            if _wrapper_takes_assignment(wrapper_name, t, options_done):
                # `env` takes ANY word containing `=` as an assignment and runs
                # what follows, before or after `--` — MEASURED, `env A.B=1 cmd`,
                # `env 1X=1 cmd`, `env =x cmd` and `env -- A=1 cmd` all run cmd,
                # so an identifier test left `env A.B=1 git push` hidden from
                # every guard. `sudo` is narrower; see _wrapper_takes_assignment.
                #
                # ONLY for those wrappers. An earlier revision applied the rule to
                # every wrapper, claiming the worst case was an over-gate. That was
                # wrong, MEASURED in bash: `nohup`, `timeout`, `nice`, `command`,
                # `time`, `stdbuf`, `setsid`, `chrt`, `ionice`, `exec` and `xargs`
                # EXECUTE a word containing `=` — `nohup ./a=b/git push` runs git —
                # so skipping it landed the resolver on `push` and HID the command.
                if _contexts is not None:
                    _contexts.append(("assignment", t))
                i += 1
                continue
            if positional > 0:
                positional -= 1
                i += 1
                continue
            break  # this bare word is the wrapped command
        if opaque:
            i = wrapper_at  # leave the segment ON the carrier — see above
            break
    result = list(argv[i:])  # redirections are NOT stripped here (see docstring)
    # Subshells left open by EARLIER segments close here too. `(export A=1; git
    # push)` splits at `;` into `(export A=1` and `git push)`: this segment opened
    # nothing, so without the carry its `)` stayed glued, the subcommand read as
    # `push)`, and no guard saw a push. MEASURED: no decision.
    #
    # The peel is by TOKEN, so a QUOTED trailing `)` inside a still-open subshell
    # is peeled too: `(echo x; git push origin 'HEAD:main)'; echo done)` pushes
    # to `main)` and reads as `HEAD:main`. That misreads an argument in the
    # over-gate direction, and it is kept on purpose. Letting the source text
    # decide which `)` are quoted was tried and REMOVED: every way that reading
    # goes wrong (`$'\''`, `${v:-{}`, nested quotes inside `"$(…)"`) left a real
    # closer glued to the verb and hid the push — MEASURED in real bash.
    open_parens += carried_open
    if open_parens and result:
        # Peel matching trailing `)` closers off the operand(s) carrying the
        # subshell close — up to the number of `(` openers consumed, scanning from
        # the end (a redirection can follow the closer: `(rm -rf /x) 2>/dev/null`).
        # A redirect target that itself ends in `)` (`(cmd) > 'log)'`) is a rare
        # form a POSITIONAL consumer resolves safe-direction via its own local
        # redirection skip (protected_paths/destructive `_REDIR_TOKEN`).
        remaining = open_parens
        j = len(result) - 1
        while remaining > 0 and j >= 0:
            if result[j] == ")":
                del result[j]
                remaining -= 1
                j -= 1
            elif result[j].endswith(")"):
                result[j] = result[j][:-1]
                remaining -= 1  # stay on j — the token may carry another glued `)`
            else:
                j -= 1
    # `uv tool run ruff@0.3.0` / `uvx pytest@8.3.5` — uv documents `<package>@<version>`
    # as a supported command name, and it executes the named tool. Left as written,
    # the exe resolves to `pytest@8.3.5`, which matches no gate looking for `pytest`:
    # MEASURED, `uvx pytest@8.3.5` exited 0 from full_suite_guard where `uvx pytest`
    # exits 2. Scoped to the uv tool-runners on purpose — this is uv's spelling, not
    # a general one, and stripping an `@` suffix off every resolved command would be
    # inventing syntax for tools that do not have it.
    #
    # Split the NAME, not the whole token. `result[0]` may be a path, and an `@` in
    # a DIRECTORY is not a version suffix: MEASURED, `uvx /opt/homebrew/opt/
    # python@3.12/bin/pytest` resolved its exe to `python`, and
    # `uvx /nix/store/abc@1/bin/rm -rf …` to `abc` — the HIDE direction, in the one
    # place this whole change exists to reveal. `python@3.12` is Homebrew's real keg
    # layout, so that is a path shape, not a contrivance.
    if via_uv_tool and result:
        head, sep, name = result[0].rpartition("/")
        if "@" in name:
            result[0] = head + sep + name.split("@", 1)[0]
    if _contexts is not None and not result and not after_wrapper:
        _contexts.append(("assignment_only", None))
    return result

_FUNCTION_DEF = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\(\)$")

# Invocation-option letters that may share a short bundle with ``-c``.  These
# are deliberately per interpreter: treating an unsupported letter as a script
# carrier makes the parser recurse into an argument the shell rejects or treats
# as a filename. The bash set comes from ``bash --help``; the dash/sh set was
# verified against the installed dash implementation, which also provides
# ``sh`` on the supported Linux hosts.
#: Option letters that consume the NEXT argv token as their value. Kept per
#: interpreter, not as one global set: `-O shopt_option` is Bash-only, and dash
#: rejects `dash -cxO extglob …` with "Illegal option -O" and runs nothing. A
#: shared set made Bash-only syntax look valid for every nested shell, so a
#: command the shell refuses was parsed as though it ran (Codex P2, PR #2112).
_C_VALUE_TAKING = {
    "bash": frozenset("oO"),
    "zsh": frozenset("oO"),
    # `sh` is keyed on a BASENAME that does not name the same binary
    # everywhere — the same argument the bundle table makes below, and this is
    # its SIBLING TABLE. Unioning one and not the other left half the bypass
    # open on exactly the host the fix was written for: MEASURED with
    # /bin/sh -> bash, `sh -O extglob -c CMD` RUNS while the parser, falling
    # back to `{o}`, could not classify `O` and reported no nested command.
    # Two tables keyed on one name must move together or the fix is a claim
    # rather than a closure.
    "sh": frozenset("oO"),
}
#: Every other supported interpreter takes `-o option` but not `-O`.
_C_VALUE_TAKING_DEFAULT = frozenset("o")

#: GNU long options that take their VALUE as the next word. MEASURED on bash 5.2:
#: `bash --help` lists sixteen long options and only these two take a value;
#: `bash --rcfile +c --norc -c CMD` runs CMD with `+c` as the rc FILE NAME, and
#: only the exact spelling is accepted (`--rcfile=FILE` and `--rcf FILE` are
#: invalid options). dash and zsh reject both names outright, so consuming the
#: value there can only over-report an invocation that runs nothing.
_LONG_OPTIONS_WITH_VALUE = frozenset({"--rcfile", "--init-file"})

#: Shells for which a LONE `+` ENDS option processing, so the next word is the
#: operand even when it looks like an option. The rest (bash, dash, ash and the
#: `sh` that resolves to one of them) skip a lone `+` as an empty bundle and keep
#: parsing (#2218). MEASURED with `<shell> + -n FILE`: zsh 5.9, ksh93u+m and
#: mksh R59 run a script NAMED `-n`; bash 5.2, dash 0.5.12 and busybox ash run
#: nothing because `-n` is still an option there.
_LONE_PLUS_ENDS_OPTIONS = frozenset({"zsh", "ksh", "mksh"})

#: Options that make the shell PARSE the script and not execute it. MEASURED on
#: bash 5.2: `bash -n -c CMD`, `bash -D -c CMD` and `bash -o noexec -c CMD` all
#: exit without running CMD. Walking past one and reporting the operand as an
#: executed command is a false block on a command that provably does nothing —
#: so they TERMINATE resolution instead of being transparent.
#:
#: `-D` is bash-only (dump translatable strings) but is harmless to treat as
#: no-exec elsewhere: the cost of a false STOP is a command we do not report,
#: and the pre-existing behaviour for an unrecognised shape is already to report
#: nothing. Erring that way costs visibility we never had.
#:
#: SPLIT BY SIGN BEHAVIOUR, because the two letters do not behave alike and
#: treating them as one set was a false block. MEASURED on bash 5.2, every cell:
#:
#:   bash -n -c CMD          no exec      bash +n -c CMD           RUNS
#:   bash -n +n -c CMD       RUNS         bash +n -n -c CMD        no exec
#:   bash -D -c CMD          no exec      bash +D -c CMD           no exec
#:   bash -c -D CMD          no exec      bash -c +D CMD           no exec
#:   bash -D +D -c CMD       no exec
#:
#: So `n` is ordinary shell state: `+n` REMOVES it and the LAST occurrence wins.
#: `D` is an invocation ACTION, not state — either sign selects dump mode and
#: nothing later can clear it. Reported as a false block on `+D` (PR #2112).
_C_NO_EXEC_STATE_LETTERS = frozenset("n")
#: Sign-independent and STICKY: once seen, execution cannot be restored.
_C_NO_EXEC_ACTION_LETTERS = frozenset("D")
#: The `-o` VALUE that does the same thing. Ordinary state like `n`: MEASURED,
#: `-o noexec +o noexec -c CMD` RUNS and `+o noexec -o noexec -c CMD` does not.
_C_NO_EXEC_OPTION_VALUES = frozenset({"noexec"})

_C_BUNDLE_OPTIONS = {
    "bash": frozenset("abcefhiklmnprstuvxBCEHPTD"),
    # MEASURED against the installed dash (and /usr/bin/sh, which IS dash here):
    # `-h`, `-r` and `-t` are rejected with "Illegal option" and nothing runs.
    # They were in this table, so the operand scan walked past them and reported
    # a command the shell never executed — a false block.
    # `sh` gets the PERMISSIVE union, deliberately, and this is the one entry
    # where the strict-is-safer instinct is backwards. The allowlist is selected
    # by the executable BASENAME, not by the binary `sh` resolves to. Here
    # /bin/sh -> dash (MEASURED: `sh -ch CMD` exits 2, "Illegal option -h"), but
    # on a clone where /bin/sh is Bash those same bundles RUN. With dash's set,
    # `_nested_script` returned "" for them and the nested command was invisible
    # to every segment-based guard — a BYPASS on those hosts.
    #
    # The two error directions are not symmetric. Too strict here HIDES a
    # command that runs; too permissive reports a command the shell refuses,
    # which costs a false block on an invocation that was never going to
    # execute. So `sh` carries the UNION of both shells' letters, and `dash`
    # keeps the strict set under its own name, where the basename really does
    # name the binary. (CodeRabbit Major, PR #2112.)
    #
    # UNION, not bash's set: the first attempt used bash's letters alone and
    # dropped `I` and `V`, which dash ACCEPTS — so `sh -cI CMD` became
    # invisible on a dash host, the same bypass in the opposite direction.
    # Caught by the existing dash-bundle tests.
    "sh": frozenset("abcefhiklmnprstuvxBCEHPTD") | frozenset("abcefilmnpsuvxCEIV"),
    "dash": frozenset("abcefilmnpsuvxCEIV"),
    "ash": frozenset("abcefhilmnprstuvx"),
    "ksh": frozenset("abcefhilmnprstuvx"),
    "zsh": frozenset("Gabcefhilmnprstuvx"),
}


def _coproc_body(argv: list[str]) -> list[str]:
    """The command run by ``coproc``, dropping its optional compound name."""
    body = argv[1:]

    # ``coproc NAME COMPOUND-COMMAND`` gives NAME to the coprocess. For
    # ``coproc NAME command`` NAME is the command itself, so only strip it when
    # the following token can open Bash's compound-command grammar.
    if (
        len(body) > 1
        and (
            body[1] in {
                "{",
                "(",
                "if",
                "while",
                "until",
                "for",
                "case",
                "select",
                "function",
            }
            or body[1].startswith("(")
        )
        and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", body[0])
    ):
        body = body[1:]

    return body


#: More launcher payloads than this in ONE segment: none is opened, and all are
#: dropped (kept unread on `Segment.dropped`), never blinding the command.
#: A count bound only; the real cost bound is the carried-work budget, separate
#: from the substitution budget, that every payload's subtree runs on.
LAUNCHER_PAYLOAD_LIMIT = 16
#: The smallest payload work budget, in characters. Reading 4 KiB of payload costs
#: milliseconds; the budget exists for the length cap (49 KiB), not short commands.
_CARRIED_WORK_FLOOR = 4096
#: `git rebase` options whose value is the next word when given separately.
_REBASE_VALUE_LONG = frozenset({"--strategy", "--strategy-option", "--onto", "-s", "-X", "-C"})
#: find's command-running actions, and whether each runs in the match's directory.
_FIND_EXEC = {"-exec": False, "-ok": False, "-execdir": True, "-okdir": True}
#: flock's whole long-option list (util-linux 2.39). getopt accepts any unique
#: prefix, so `--wai 1` is `--wait 1`; anything else makes the grammar unknown.
_FLOCK_LONG = (
    "shared", "exclusive", "unlock", "nonblock", "nb", "close", "no-fork", "wait",
    "timeout", "conflict-exit-code", "verbose", "command", "help", "version",
)
_FLOCK_LONG_VALUE = frozenset({"wait", "timeout", "conflict-exit-code"})
_FLOCK_SHORT = frozenset("sexunoFvwEhV")
_FLOCK_SHORT_VALUE = frozenset("wE")


def _flock_payload(argv: list[str]) -> str | None:
    """The command flock runs, or None when its grammar is unknown or it runs none.

    flock stops option parsing at the lock file; after it comes either
    ``-c|--command STRING`` (matched literally) or the command's argv. ``-c``
    BEFORE the file is rejected by flock itself (MEASURED, util-linux 2.39.3).
    An option outside the closed lists, an ambiguous prefix, ``--help`` or
    ``--version`` returns None: guessing an arity is how a wrapper walk eats the
    command word."""
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            i += 1
            break
        if tok.startswith("--"):
            name, eq, _ = tok[2:].partition("=")
            matches = [o for o in _FLOCK_LONG if o.startswith(name)] if name else []
            resolved = name if name in _FLOCK_LONG else (matches[0] if len(matches) == 1 else None)
            if resolved is None or resolved in ("command", "help", "version"):
                return None
            i += 2 if resolved in _FLOCK_LONG_VALUE and not eq else 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            consumed = 1
            for k, ch in enumerate(tok[1:], 1):
                if ch not in _FLOCK_SHORT or ch in "hV":
                    return None
                if ch in _FLOCK_SHORT_VALUE:
                    consumed = 2 if k == len(tok) - 1 else 1
                    break
            i += consumed
            continue
        break
    after = argv[i + 1:]
    if not after:
        return None
    if after[0] in ("-c", "--command"):
        return after[1] if len(after) > 1 else None
    return shlex.join(after)


def _git_alias_payload(argv: list[str], k: int) -> tuple[str, bool] | None:
    """The command a ``-c alias.<sub>=VALUE`` for this subcommand runs.

    Git uses the LAST value of a key, so only the last matching pair opens (each
    pair carrying the whole tail is what made nested aliases fan out). A ``!``
    value is a shell command run at the repository top; any other value is a git
    command line, rebuilt with the outer global options (``-C``, ``--git-dir``)
    so it is read against the same repository. Git ignores an alias that shadows
    a builtin; opening one anyway only refuses a command nobody types.
    ``--config-env`` and ``GIT_CONFIG_*`` aliases keep their value in the
    environment, so they are not opened (#4561)."""
    sub = argv[k].lower()
    globals_, value, j = [], None, 1
    while j < k:
        tok = argv[j]
        if tok == "-c" and j + 1 < k:
            key, eq, val = argv[j + 1].partition("=")
            if eq and key.lower() == f"alias.{sub}":
                value = val
            else:
                globals_ += [tok, argv[j + 1]]
            j += 2
            continue
        globals_.append(tok)
        j += 1
    if value is None:
        return None
    tail = (" " + shlex.join(argv[k + 1:])) if len(argv) > k + 1 else ""
    if value.startswith("!"):
        return value[1:] + tail, True
    # A plain value is split by git itself (no shell), so `|`, `;`, `$(…)` and
    # ` #` in it are data: spliced in as shell text they invented segments, and a
    # `#` hid every word after it, the gated verb included (git reads `-C #` as an
    # option value). git's own rules, not shlex's: a review measured `"pu\sh"`
    # running a push that shlex read as `pu\sh`.
    words = _git_split_cmdline(value)
    if words is None:
        return None
    return shlex.join(["git", *globals_, *words, *argv[k + 1:]]), False


def _git_split_cmdline(value: str) -> list[str] | None:
    """git's ``split_cmdline`` (alias.c), which splits a plain alias value.

    No shell: whitespace splits, ``'`` and ``"`` quote, and a backslash takes the
    next character literally except inside single quotes, so ``"pu\\sh"`` is
    ``push`` (shlex keeps that backslash). The first word starts at the first
    character, so a leading space gives an empty first word, as in git. A
    trailing backslash or an unclosed quote is None: git refuses that alias."""
    words, word, quoted, i = [], [], "", 0
    while i < len(value):
        c = value[i]
        if not quoted and c in " \t\n\r":
            words.append("".join(word))
            word = []
            while i + 1 < len(value) and value[i + 1] in " \t\n\r":
                i += 1
        elif not quoted and c in "'\"":
            quoted = c
        elif c == quoted:
            quoted = ""
        else:
            if c == "\\" and quoted != "'":
                i += 1
                if i == len(value):
                    return None
                c = value[i]
            word.append(c)
        i += 1
    if quoted:
        return None
    words.append("".join(word))
    return words


def _rebase_exec_payloads(rest: list[str]) -> list[str]:
    """Every ``--exec`` command given to ``git rebase``, in each spelling git
    accepts: ``-x CMD``, ``-xCMD``, a short bundle carrying ``x`` (``-ix CMD``),
    and ``--exec``/``--exe``/``--ex`` with or without ``=``. A bundle letter that
    takes a value (``-s``, ``-X``, ``-C``, ``-S``) ends the scan of that bundle."""
    out = []
    j = 0
    while j < len(rest):
        tok = rest[j]
        if tok == "--":
            break
        name, eq, val = tok.partition("=")
        if name in _REBASE_VALUE_LONG and not eq:
            j += 2  # its value is the next word, never a command
            continue
        if name in ("--exec", "--exe", "--ex"):
            if eq:
                out.append(val)
            elif j + 1 < len(rest):
                out.append(rest[j + 1])
                j += 1
        elif tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
            for n, ch in enumerate(tok[1:], 1):
                if ch == "x":
                    if n < len(tok) - 1:
                        out.append(tok[n + 1:])
                    elif j + 1 < len(rest):
                        out.append(rest[j + 1])
                        j += 1
                    break
                if ch in "sXC":
                    if n == len(tok) - 1:
                        j += 1  # the bundle's last letter takes the next word
                    break
                if ch == "S":  # an optional value, attached only
                    break
        j += 1
    return out


def _launcher_payloads(argv: list[str]) -> list[tuple[str, str, bool | None]]:
    """``(command, launcher, runs elsewhere)`` for each command a launcher in
    ``argv`` runs, read from its own grammar. ``launcher`` is the spelling a
    refusal names. Empty for anything else, and for any form whose grammar this
    table does not model: a missed form keeps today's behaviour (the payload is
    simply not read), so the table can only ADD what guards see (#2997). "Runs
    elsewhere" is None for a payload whose start is unknown; the caller keeps it
    unread on ``Segment.dropped``."""
    if not argv:
        return []
    name = _basename(argv[0])
    out: list[tuple[str, str, bool | None]] = []
    if name == "find":
        i = 1
        while i < len(argv):
            elsewhere = _FIND_EXEC.get(argv[i])
            if elsewhere is None:
                i += 1
                continue
            j = i + 1
            while j < len(argv) and not (argv[j] == ";" or (argv[j] == "+" and argv[j - 1] == "{}")):
                j += 1
            if j < len(argv) and j > i + 1:  # find refuses an action with no terminator
                words = argv[i + 1:j]
                out.append((shlex.join(words), "find", elsewhere))
                # An action word inside the span may be a predicate's VALUE read as an
                # action (`-name -exec -exec git … \;`: find takes the first `-exec`
                # as the pattern), so where the payload starts is unknown. The span is
                # still opened (what it may run stays visible to every guard) and is
                # ALSO kept unread (None) on `dropped`, where the push gate's
                # names-git rule decides; a review measured the opened span alone,
                # read as a command named `-exec`, passing the gate.
                if any(word in _FIND_EXEC for word in words):
                    out.append((shlex.join(words), "find", None))
            i = j + 1
    elif name in ("busybox", "toybox"):
        if len(argv) > 1 and not argv[1].startswith("-"):
            out.append((shlex.join(argv[1:]), name, False))
    elif name == "flock":
        payload = _flock_payload(argv)
        if payload:
            out.append((payload, "flock", False))
    elif name == "git":
        k = git_subcommand_index(argv)
        if k is None:
            return out
        alias = _git_alias_payload(argv, k)
        if alias is not None:
            out.append((alias[0], "git alias", alias[1]))
        sub, rest = argv[k], argv[k + 1:]
        if sub == "submodule":
            j = 0
            while j < len(rest) and rest[j] in ("-q", "--quiet"):
                j += 1
            if j < len(rest) and rest[j] == "foreach":
                j += 1
                while j < len(rest) and rest[j] in ("--recursive", "-q", "--quiet"):
                    j += 1
                if j < len(rest):
                    # git runs `sh -c '<first> "$@"'`: the first word is shell source,
                    # the rest stay data (MEASURED, git 2.43: `foreach printf '%s'
                    # 'a; b'` prints `a; b`), so only the first is left unquoted.
                    args = rest[j + 1:]
                    payload = rest[j] + (" " + shlex.join(args) if args else "")
                    out.append((payload, "git submodule foreach", True))
                    # A first word that resets or reads the positional words
                    # (`'set -- push; git' x`) changes what "$@" holds, so the data
                    # the payload keeps quoted may not be what runs: also unread.
                    if args and re.search(r"\bset\b|\bshift\b|\$", rest[j]):
                        out.append((payload, "git submodule foreach", None))
        elif sub == "rebase":
            out.extend((cmd, "git rebase --exec", True) for cmd in _rebase_exec_payloads(rest))
        elif sub == "bisect" and rest[:1] == ["run"] and len(rest) > 1:
            out.append((shlex.join(rest[1:]), "git bisect run", True))
    elif re.fullmatch(r"git-[a-z][a-z0-9-]*", name):
        tail = (" " + shlex.join(argv[1:])) if len(argv) > 1 else ""
        out.append((f"git {name[4:]}{tail}", name, False))
    return out


def _embedded_commands(
    argv: list[str],
    raw_argv: list[str] | None = None,
) -> list[str]:
    """Return command bodies embedded in shell constructs."""
    if not argv:
        return []

    if raw_argv is None:
        raw_argv = argv

    if argv[0] == "case":
        try:
            start = raw_argv.index("in") + 1
        except ValueError:
            return []

        for i, token in enumerate(raw_argv[start:], start):
            if token.endswith(")") and i + 1 < len(raw_argv):
                return [shlex.join(raw_argv[i + 1 :])]

        return []

    # A parenthesized case pattern such as `(b) git push ...` is stripped
    # by `_strip_wrappers()` before reaching `argv`. Use the raw token so
    # the pattern itself is not mistaken for the executable.
    if (
        len(raw_argv) > 1
        and raw_argv[0].startswith("(")
        and raw_argv[0].endswith(")")
    ):
        return [shlex.join(raw_argv[1:])]

    if argv[0].endswith(")") and len(argv) > 1:
        return [shlex.join(argv[1:])]

    if argv[0] == "function" and len(argv) > 2:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", argv[1]):
            return []

        body_index = 2

        # `function NAME () { ... }` is also valid Bash syntax.
        if argv[2] == "()":
            body_index = 3
            if len(argv) <= body_index:
                return []

        if argv[body_index] in {
            "{",
            "(",
            "if",
            "while",
            "until",
            "for",
            "case",
            "select",
        }:
            if argv[body_index] == "{":
                return [shlex.join(argv[body_index + 1 :])]
            return [shlex.join(argv[body_index:])]

        return []

    if (
        (
            _FUNCTION_DEF.match(argv[0])
            and len(argv) > 2
            and argv[1] == "{"
        )
        or (
            len(argv) > 3
            and argv[0].isidentifier()
            and argv[1] == "()"
            and argv[2] == "{"
        )
    ):
        start = 2 if argv[1] == "{" else 3
        return [shlex.join(argv[start:])]

    if argv[0] == "coproc" and len(argv) > 1:
        return [shlex.join(_coproc_body(argv))]

    return []


#: Characters that make a shell WORD mean something other than what it spells.
#: shlex implements quote removal and backslash escapes faithfully and implements
#: NO expansion whatsoever, so a word carrying one of these tokenizes CLEANLY into
#: a token that is not the word bash finally runs. That is the whole shape of the
#: problem this module cannot otherwise see: :func:`untokenizable` answers "did the
#: parse fail", and here the parse SUCCEEDS while resolving something else.
#:
#: An ALLOWLIST over SUBSTITUTION, deliberately, and scoped in that word because
#: the scope is the part that keeps being overstated. These two characters open a
#: substitution in bash's word grammar — parameter, command, arithmetic, and every
#: quoting form layered over them — so a word free of both is a word shlex and bash
#: agree on AS FAR AS SUBSTITUTION GOES. Enumerating spellings instead (which
#: quoting form, which encoding) would be a denylist, and a denylist on a safety
#: boundary is a treadmill whose every miss is a hole.
#:
#: THIS IS NOT THE COMPLETE SET OF WORD-GENERATING CONSTRUCTS, and saying otherwise
#: is the specific mistake this file keeps repeating. #1686's docstring called a
#: hex-encoded verb "the one residual" and was already wrong when written. An
#: earlier revision of THIS comment claimed the two characters covered the class
#: and was falsified in review by BRACE expansion, which generates words without
#: either of them. A LATER revision then listed brace expansion as COVERED without
#: qualification, and was falsified the same way: it is covered in VERB POSITION,
#: and a brace group in an option's VALUE slot is a different, open case. Twice is
#: a pattern, so the columns below name a POSITION as well as a construct.
#:
#:   COVERED  substitution        in verb position, via these two characters
#:   COVERED  brace expansion     in verb position, via :func:`_has_brace_expansion`
#:                                — ``{a,b}``, ``{a..b}``
#:   LEFT     ANY expansion in a  A value-taking option's value is skipped unread
#:            VALUE slot          (see :func:`_verb_unresolved`), in BOTH the split
#:            (either option      (``-C <v>``) and attached (``--git-dir=<v>``)
#:             form)              forms — they are one command to bash and answer
#:                                the same here. So an expansion there can INJECT a
#:                                verb the parse never sees, with argv intact.
#:                                PRE-EXISTING and not
#:                                made worse here: measured base-vs-branch, these
#:                                shapes are ALLOW on both. Left because the price is
#:                                the wrong shape — MEASURED over 129,179 real
#:                                commands, flagging a non-literal value slot fires on
#:                                711 of them (0.55%, 0.44% of invocations), against
#:                                15 for everything this module currently moves. The
#:                                dominant shape is ``git -C $WT`` on a worktree path,
#:                                which is ordinary work here, so closing it would
#:                                trade a 47x over-block for a residual nothing in the
#:                                corpus exercises. `_word_continues` covers only the
#:                                narrow sub-case where the value is the unterminated
#:                                HEAD of a split word.
#:                                RE-MEASURED from the GRAMMAR rather than the corpus
#:                                after a corpus null result was wrong three times:
#:                                384 generated cells over program x option form x
#:                                construct x position, each evaluated under four
#:                                environments so a slot that CAN move the verb is
#:                                identified by watching it move rather than by
#:                                argument. This slot moves; every other new refusal
#:                                sits on a slot that also moves.
#:   LEFT     tilde expansion     applies only at the start of a word and only up to
#:                                the first ``/``, which is strictly ahead of the
#:                                basename :func:`_basename` reads. ``~/venv/bin/python``
#:                                is ``python`` under every value of HOME, so flagging
#:                                it would cost the common shape and buy nothing.
#:   LEFT     pathname expansion  (``*?[``) a REAL residual, not a safe one. A glob
#:                                resolves against FILENAMES, so ``git pu*`` becomes a
#:                                verb only if a file of that name already exists in the
#:                                working directory, and otherwise stays the literal word
#:                                git rejects. Closing it means flagging every ordinary
#:                                ``ls *.py``-shaped word in verb position for a hazard
#:                                that also needs a planted file.
#:
#:   LEFT     a QUOTED or        `shlex` removes quotes before this check runs, so
#:            ESCAPED verb word  ``git '$ACTION'`` and ``git pu\\{s,s\\}h`` are
#:                               flagged although bash leaves both literal
#:                               (VERIFIED through an argv-printing shim). An
#:                               over-block, so the direction is safe.
#:                               PRICED before deciding: MEASURED over 69,259 real
#:                               commands, 12 git/gh segments are flagged at all and
#:                               exactly ONE is flagged on a quoted word — and that
#:                               one is ``gh pr "$M" --help``, which the row below
#:                               already covers. Closing it needs the RAW quoting to
#:                               survive into this check, and neither cheap route is
#:                               sound: an INDEX into the raw tokens does not survive
#:                               :func:`_strip_wrappers`, and matching by VALUE fails
#:                               OPEN — in ``git $ACTION '$ACTION'`` the quoted twin
#:                               would clear the active one. A structural change to
#:                               this pipeline is not worth 1 in 69,259; a fail-open
#:                               shortcut is not worth anything.
#:   LEFT     a TERMINAL mode    ``git --help <topic>``, ``git --html-path`` and
#:            (help / path)      ``gh --help pr <verb>`` cannot run an operation, but
#:                               the walk below treats every option as something to
#:                               skip and reaches the non-literal word after them, so
#:                               a help query on a shell-built topic is refused.
#:                               An over-block, and the only one here whose closure
#:                               would be an OPEN SET: it needs a list of every git
#:                               and gh mode that consumes the remaining words as
#:                               documentation, which grows whenever those tools do.
#:                               This module has already paid for enumerating another
#:                               project's CLI once (see _RUN_CARRIER_VALUE_FLAGS),
#:                               and the price of the residual is one refused help
#:                               command against a list nobody can finish.
#:   LEFT     a NESTED shell     Brace rules here are BASH's, and they are applied to
#:            that is not bash   every nested script regardless of the interpreter
#:                               that will run it. MEASURED on this box, where
#:                               ``/bin/sh`` is dash: ``pus{h..h}`` expands to
#:                               ``push`` under bash and stays LITERAL under dash, so
#:                               ``dash -c 'git pus{h..h} || echo fallback'`` has its
#:                               git verb flagged unresolved and the compound refused,
#:                               though dash hands git an invalid subcommand and the
#:                               fallback is what actually runs. An over-block, so the
#:                               direction is safe, and it is NOT closed here: doing
#:                               so means propagating each nested interpreter's
#:                               expansion semantics through the parse, a structural
#:                               change to the path nine guards read that belongs in
#:                               its own change rather than at the end of this one.
#:                               UNPRICED — the rate is not measured, and this row
#:                               does not claim it is rare.
#:
#: A construct absent from both columns is UNEXAMINED, not covered. Add it to a
#: column rather than assuming the columns are exhaustive.
_EXPANSION_MARKS = ("$", "`")


class _DispatcherSpec(NamedTuple):
    """How one dispatcher's leading options behave, so a walk can find the verb.

    ``closed_world`` is the load-bearing field. When it is True, an option in
    NONE of the three sets leaves the verb UNESTABLISHED rather than assumed
    harmless — the inversion that stops an unlisted value-consumer putting its
    own VALUE in the verb slot. It is per-exe because the two dispatchers differ
    in a way that was MEASURED rather than assumed:

    * **git** — accepts options this module has never heard of, and 726 of the
      750 candidates its own strings table yields are rejected while a handful
      consume a value. Three such options (``--config-env``, ``--attr-source``,
      ``--shallow-file``) each let a LITERAL force-publish past this guard
      before they were listed. Closed world.
    * **gh** — ``gh --bogus-flag x pr view 1`` exits 1 with "unknown flag" and
      runs nothing, so an unlisted gh option cannot hide a verb; gh's parser
      closes the open set for us. Open world, and making it closed would be pure
      over-block with no hazard behind it.

    ``glued_value_shorts`` is likewise measured, and the two disagree:
    ``gh -Rcli/cli pr view 1`` exits 0, while ``git -C/tmp/x rev-parse`` and
    ``git -cuser.name=x config`` both exit 129 with "unknown option". So gh's
    ``-R`` carries an attached value and git's shorts do not.
    """

    value_flags: frozenset[str]  # consume the FOLLOWING token as their value
    groups: frozenset[str]  # a group name; the next bare word is the verb
    valueless: frozenset[str] = frozenset()  # accepted, consume nothing
    no_subcommand: frozenset[str] = frozenset()  # BARE form runs no subcommand
    # ATTACHED form runs no subcommand. A separate set because the two are
    # mirror images and one field cannot hold both: MEASURED on git 2.43,
    # `--exec-path` is terminal BARE and runs the subcommand when attached,
    # while `--list-cmds=main` is terminal ATTACHED and is rejected bare.
    no_subcommand_attached: frozenset[str] = frozenset()
    closed_world: bool = False  # an option in none of the above ⇒ verb unknown
    glued_value_shorts: frozenset[str] = frozenset()  # `-Rvalue` is one token


#: Programs whose FIRST WORDS choose the operation, so the verb is not argv[0].
#: ``git push`` is one word; ``gh pr merge`` is two, because ``pr`` is a group
#: rather than an operation. Field meanings are on :class:`_DispatcherSpec`.
#:
#: MIRRORS THE CONSUMERS — :func:`git_subcommand` and :func:`gh_pr_subcommand` —
#: rather than modelling each CLI's grammar, and the difference is not cosmetic. A
#: generic "the verb is the first N bare words" rule reads one word too far for
#: every gh command that is not ``gh pr``: MEASURED over 129,179 real commands, it
#: flagged 1,830 ``gh api <endpoint>`` invocations, whose endpoint is an ARGUMENT
#: that routinely interpolates an issue number or a sha. A verb rule that reads an
#: argument is not a stricter verb rule, it is a different and wrong one.
_VERB_DISPATCHERS: dict[str, _DispatcherSpec] = {
    "git": _DispatcherSpec(
        value_flags=frozenset(_GIT_OPTS_WITH_ARG),
        groups=frozenset(),
        valueless=_GIT_OPTS_VALUELESS,
        no_subcommand=_GIT_OPTS_NO_SUBCOMMAND,
        no_subcommand_attached=_GIT_OPTS_NO_SUBCOMMAND_ATTACHED,
        closed_world=True,
    ),
    "gh": _DispatcherSpec(
        value_flags=frozenset({"-R", "--repo"}),
        groups=frozenset({"pr"}),
        glued_value_shorts=frozenset({"-R"}),
    ),
}


_BRACE_INT = re.compile(r"^[+-]?[0-9]+$")
#: Bash's character-range domain, which is ASCII and NOT :meth:`str.isalpha`.
#: See the comment at the end of :func:`_brace_range_expands`.
_ASCII_ALPHA = re.compile(r"^[A-Za-z]$")


def _brace_range_expands(token: str, starts: list[int], end: int) -> bool:
    """Whether ``{`` + the parts at *starts* + ``}`` at *end* is a bash RANGE.

    Grammar MEASURED against bash through an argv-printing shim rather than read
    off a manual, because the two disagree in both directions:

        expands   {a..c} {1..3} {3..1} {a..a} {01..03} {-2..0} {+1..3} {A..c}
                  {z..x} {1..9..2} {a..e..2} {1..3..-1} {1..3..01} {1..2..0}
        literal   {foo..bar} {ab..cd} {a..bb} {1..a} {a..1} {..} {1..} {..3}
                  {1..2..}

    So both endpoints are integers (sign and leading zeros allowed), OR both are
    exactly one ALPHABETIC character — `{1..a}` is literal, so "both single
    characters" is not the rule. An increment must itself be an integer, and
    ZERO is not special: `{1..2..0}` expands.

    Slices are taken only for a real range candidate, and sibling groups cover
    disjoint spans, so the slicing across a whole token sums to its length.
    """
    if not 2 <= len(starts) <= 3:
        return False
    bounds = [*starts, end + 2]  # +2 so the last part's `..` trim is uniform
    parts = [token[bounds[k] : bounds[k + 1] - 2] for k in range(len(starts))]
    if len(parts) == 3 and not _BRACE_INT.match(parts[2]):
        return False  # `{1..2..x}` and `{1..2..}` are literal to bash
    lo, hi = parts[0], parts[1]
    if _BRACE_INT.match(lo) and _BRACE_INT.match(hi):
        return True
    # ASCII, not :meth:`str.isalpha`. Python's is Unicode-wide and bash's character
    # ranges are not: MEASURED, bash leaves ``{é..ê}``, ``{α..γ}`` and ``{é..é}``
    # literal under both ``C`` and ``C.UTF-8``, while ``isalpha()`` called all three
    # ranges. That over-reported an expansion, which routes a verb to the blind-spot
    # net and refuses a command bash would have run unexpanded.
    #
    # ``_BRACE_INT`` needs no equivalent repair: ``[0-9]`` is a literal range and is
    # already ASCII-only, so an Arabic-Indic digit falls through to here and is
    # correctly rejected by the same test.
    return len(lo) == 1 and len(hi) == 1 and _ASCII_ALPHA.match(lo) and _ASCII_ALPHA.match(hi)


def _has_brace_expansion(token: str) -> bool:
    """Whether *token* carries a bash BRACE EXPANSION — ``{a,b}`` or ``{a..b}``.

    Brace expansion generates words with no substitution character anywhere, so it
    is invisible to :data:`_EXPANSION_MARKS` and needed its own check. shlex keeps
    the braces verbatim, which is one more way a token can tokenize cleanly into
    something bash never runs.

    A brace group expands only when its top level holds a COMMA or a ``..`` range —
    ``{a}`` and ``{}`` are literal to bash, and treating them as expansion would
    flag ordinary text. Nesting is tracked so the comma of an INNER group does not
    make an outer literal group look expandable, matching bash, which expands
    ``{{a,b}}`` via the inner group.

    THE RANGE FORM IS WHY THIS IS A RULE AND NOT A FOOTNOTE. A comma list always
    emits at least two words, so it lands an extra argument next to the verb and
    corrupts the rest of argv — real, but self-limiting. A range with identical
    endpoints emits exactly ONE word: ``pus{h..h}`` is a single ``push``, argv
    intact. VERIFIED against bash itself through a shim that prints its own argv,
    rather than reasoned about — the two forms look alike and behave differently,
    and the difference is the whole severity of the case.

    ONE LEFT-TO-RIGHT PASS, and that is a security property rather than a matter of
    taste. The first version of this scan restarted an inner walk at every ``{``,
    so a token of unterminated openers cost O(n^2): MEASURED on this function,
    0.014s at 500 characters, 5.5s at 8,000, and 173s at
    :data:`MAX_COMMAND_CHARS` — against guards registered with a 10-second wall
    clock. The hook contract is explicit that a timed-out hook does not block the
    tool call, so a guard that runs out of clock PERMITS, and this module feeds
    nine of them: one crafted word would have disengaged the lot. A stack of
    per-group flags answers the same question without ever re-reading a character,
    because a ``{`` already passed can only ever be the group the next ``}``
    closes.

    The stack entry is that group's own "saw a top-level comma or range" flag, so
    the innermost open group is the one a separator belongs to — which is exactly
    the nesting rule above, expressed without a second traversal.
    """
    # FLAT containers, one set for the whole scan. Not a per-group object: the
    # cost probe scans tens of thousands of unterminated `{`, and an object plus
    # a list per opener is that many GC-tracked allocations — measured as a
    # linearity failure even though the algorithm is linear. bytearrays are not
    # GC-tracked at all.
    comma = bytearray()
    nested = bytearray()
    base: list[int] = []
    starts: list[int] = []
    i, n = 0, len(token)
    while i < n:
        c = token[i]
        if c == "{":
            if comma:
                nested[-1] = 1
            comma.append(0)
            nested.append(0)
            base.append(len(starts))
            starts.append(i + 1)
        elif c == "}":
            if comma:
                had_comma = comma.pop()
                had_nested = nested.pop()
                first = base.pop()
                if had_comma:
                    return True  # this group expands, so the whole word does
                # A nested group's braces sit inside this group's text, and no
                # valid endpoint contains one — so a range cannot survive
                # nesting. bash agrees: `{a..{b,c}}` expands through the INNER
                # comma, which that group already reported, not through this `..`.
                if not had_nested and _brace_range_expands(token, starts[first:], i):
                    return True
                del starts[first:]
        elif comma:  # a separator belongs to the INNERMOST open group
            if c == ",":
                comma[-1] = 1
            elif c == "." and i + 1 < n and token[i + 1] == ".":
                starts.append(i + 2)
                i += 1
        i += 1
    return False  # openers never closed — bash leaves them alone, so do we


#: Longest verb-position WORD this module will read before giving up on it.
#:
#: A second line of defence, not the primary one: the scans this bounds are all
#: linear now, and a linear pass over even a :data:`MAX_COMMAND_CHARS` word costs
#: microseconds. It exists because the primary defence is "every scanner here stays
#: linear", which is an invariant a future edit can break silently — and the way it
#: broke once already was a nested loop that looked perfectly ordinary. A bound
#: cannot be forgotten the way a complexity argument can.
#:
#: FAILS CLOSED, which is the whole point of putting it here rather than making it
#: a truncation. An over-long word is one this module has declined to establish, and
#: this PR's own principle is that a verb it cannot establish is unestablished
#: rather than absent — so :func:`_word_is_literal` says "not literal" and the word
#: routes to the blind-spot net. Truncating and judging the prefix would be the
#: opposite: a confident answer about a word nobody read.
#:
#: DERIVED, not chosen. MEASURED over 129,179 real commands from this install's
#: transcripts, the longest word ever reaching :func:`_word_is_literal` is 3,176
#: characters (a line of prose inside a here-doc body, not a verb anyone typed);
#: 481 words exceed 1,024. The cap sits above the observed maximum with headroom,
#: so it costs zero flips on observed traffic — verified in the same two-stage
#: measurement as the rest of this change.
_MAX_VERB_WORD_CHARS = 4096


def _word_is_literal(token: str) -> bool:
    """Whether *token* means, to bash, exactly the characters it spells.

    Covers the constructs named beside :data:`_EXPANSION_MARKS`, and only those.
    Tilde and pathname expansion are deliberately out, with reasons recorded there.

    An over-long word is NOT literal — see :data:`_MAX_VERB_WORD_CHARS`. That is
    the fail-closed direction: this module declined to read the word, and declining
    to read is not evidence that the word is harmless.
    """
    if len(token) > _MAX_VERB_WORD_CHARS:
        return False
    if any(mark in token for mark in _EXPANSION_MARKS):
        return False
    return not _has_brace_expansion(token)


def _word_continues(token: str) -> bool:
    """Whether *token* is only PART of a bash word, so the next tokens are its tail.

    An UNQUOTED ``$( … )`` containing a space is ONE word to bash and SEVERAL tokens
    to shlex, which splits on that space like any other. Every position after it is
    then off by however many tokens the substitution contributed — so a walk that
    counts positions is reading a different word than bash will.

    This matters at exactly one place: the token a value-taking option consumes.
    Everywhere else the walk already inspects the token itself, and a partial
    substitution carries the ``$`` or the backtick that :func:`_word_is_literal`
    catches. The consumed value is the one token skipped unread — and skipping the
    HEAD of a split word leaves the walk pointing at that word's TAIL, which can be
    an ordinary-looking literal with the real verb sitting behind it.

    Detects an unterminated ``$(`` and an odd backtick count. Deliberately ignores
    parentheses NOT opened by ``$`` — ``--format=%(refname)`` is data, and treating
    its parens as syntax is how a rule like this starts flagging ordinary work.
    MEASURED over 129,179 real commands: this adds ZERO flags on top of the verb
    rule.

    WHAT IT CLOSES, stated narrowly because a wider claim was wrong. It closes the
    case where the skipped value is the unterminated HEAD of a split word — nothing
    more. It does NOT close "the position-shift case" in general, which an earlier
    revision of this docstring claimed: a value that is a plain ``$VAR`` or a brace
    group is a single, terminated token, so neither test here fires, and the walk
    skips it and runs out of words. A value that EXPANDS to several words then
    injects a verb the parse never sees at all. That is the LEFT-column entry beside
    :data:`_EXPANSION_MARKS`, it is PRE-EXISTING rather than introduced here, and the
    711-command price of closing it is recorded there.

    Zero added flags is therefore not evidence of coverage. It is what a narrow test
    costs, and the two facts are easy to confuse — which is how the wider claim got
    written next to the smaller number in the first place.
    """
    depth = 0
    saw_sub = False
    i, n = 0, len(token)
    while i < n:
        if token[i] == "$" and i + 1 < n and token[i + 1] == "(":
            depth += 1
            saw_sub = True
            i += 2
            continue
        if depth:
            if token[i] == "(":
                depth += 1
            elif token[i] == ")":
                depth -= 1
        i += 1
    return (saw_sub and depth > 0) or token.count("`") % 2 == 1


def _option_name(tok: str, spec: _DispatcherSpec) -> tuple[str, bool]:
    """Split an option token into its NAME and whether its value rides along.

    Three spellings of the same option must answer the same, because they are
    the same command to the program: ``--repo o/r``, ``--repo=o/r``, ``-Ro/r``.
    Before this, the glued short form did not — ``_verb_unresolved`` split on
    ``=`` only, so ``-R$REPO`` was tested WHOLE, read as an unreadable option
    name, and flagged, while ``-R $REPO`` and ``--repo=$REPO`` passed. MEASURED
    on the merged tree: True / False / False for one command written three ways.

    The glued form is recognised only for shorts the spec LISTS, because
    acceptance is per-program and was measured both ways: gh takes
    ``-Rcli/cli``, git rejects ``-C/tmp/x`` and ``-cuser.name=x`` outright. A
    blanket rule would read a value off a token git never accepts.
    """
    if "=" in tok:
        return tok.split("=", 1)[0], True
    if not tok.startswith("--") and len(tok) > 2 and tok[:2] in spec.glued_value_shorts:
        return tok[:2], True
    return tok, False


def _verb_unresolved(argv: list[str]) -> bool:
    """Whether this argv's VERB — the words that decide WHICH operation runs —
    cannot be established by the parse.

    TWO CAUSES, and they are not the same kind of fact. The first is a shell
    expansion standing where a verb-deciding word should be: the text is not
    there to read. The second is an option this module cannot CLASSIFY on a
    dispatcher whose world is closed (:attr:`_DispatcherSpec.closed_world`) —
    the text is perfectly readable, and the parse still cannot say which word is
    the verb, because an unlisted option that consumes a value puts that VALUE
    in the verb slot.

    The second cause is the inversion this function exists to carry. Before it,
    an unlisted ``-``-prefixed token was stepped over alone, so the walk
    answered CONFIDENTLY and WRONGLY: ``git --future-opt somevalue push --force``
    resolved its verb to ``somevalue``, every gate keyed on ``push`` stood down,
    and nothing reported a difficulty. Three real options behaved exactly that
    way on this guard. Now an unclassified option is reported here, the same way
    an unreadable one is, and the callers that already refuse an unresolved verb
    refuse it — failing closed and visibly instead of open and silently.

    Two positions qualify for the expansion cause, and only these two:

    * the executable's BASENAME. Only the basename, because that is what
      :func:`_basename` reads and what a gate compares: ``$HOME/bin/git`` and
      ``~/venv/bin/python`` resolve to ``git`` and ``python`` no matter what the
      leading component expands to, so flagging them would be a pure over-block
      with no hazard behind it. ``/usr/bin/$X`` does NOT resolve, and is flagged.
    * for a multi-verb dispatcher, the words that select the subcommand — plus any
      option word passed on the way to it, because an unreadable option can shift
      which word lands in the verb slot, and plus the VALUE of a value-taking
      option when that value is only the head of a split word (see
      :func:`_word_continues`), for the same reason one step removed.

    An ARGUMENT is deliberately out of scope. ``git commit -m "$msg"``,
    ``rm "$f"``, ``echo $PATH`` are ordinary work; a gate that asked about every
    variable in every argument would be turned off within a week, and the failure
    this closes is specifically that the OPERATION is unestablished while the
    parse reports success. What an unresolved argument costs a path or flag gate
    is a different question with a different answer, and is not answered here.

    Returns False for an empty argv — nothing executes, so there is no verb.
    """
    return _verb_walk(argv)[0]


def _unclassified_global(argv: list[str]) -> str:
    """The option that made this argv's verb unestablished, or ``""``.

    Distinguishes the two causes of :func:`_verb_unresolved` so a refusal can
    name a remedy that applies. Both answers come out of ONE walk
    (:func:`_verb_walk`) rather than a second copy of it — two walks of the same
    grammar disagreeing is the defect class this change exists to close, so a
    fresh walk written to REPORT on that class would be the first thing to
    diverge from it.
    """
    return _verb_walk(argv)[1]


def _verb_walk(argv: list[str]) -> tuple[bool, str]:
    """``(verb is unestablished, the unclassifiable option that made it so)``.

    The second element is ``""`` whenever the cause is an unreadable word
    rather than an unrecognised option, so a caller can tell an expansion from
    a classification gap without walking the argv again.
    """
    if not argv:
        return False, ""
    if not _word_is_literal(_basename(argv[0])):
        return True, ""
    spec = _VERB_DISPATCHERS.get(_basename(argv[0]))
    if spec is None:
        return False, ""
    groups = spec.groups
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok.startswith("-"):
            # AN OPTION. Only its NAME can decide where the verb sits, so only the
            # NAME is read. An ATTACHED value (``--git-dir=<value>``) rides inside
            # the same shlex token, and testing the whole token reads a VALUE as
            # though it were a verb — which made an ordinary ``git --git-dir=$DIR
            # status`` ask for approval while the identical SPLIT form did not. The
            # two forms are the same command to bash, so they answer the same here.
            #
            # An unreadable option NAME still returns True: it can expand to a
            # value-taking flag and consume the following word, which shifts what
            # lands in the verb slot.
            name, value_attached = _option_name(tok, spec)
            if not _word_is_literal(name) or _word_continues(tok):
                return True, ""
            if value_attached and name in spec.no_subcommand_attached:
                # ATTACHED-only terminal (`--list-cmds=main`): nothing gated runs.
                return False, ""
            if name in spec.no_subcommand and not value_attached:
                # git handles it; no subcommand runs, so none is hidden.
                #
                # BARE ONLY, and the qualifier is the whole point. MEASURED with
                # a marker only the subcommand can print: `git --exec-path
                # config --get <marker>` does NOT run it, while
                # `git --exec-path=<path> config --get <marker>` DOES — the
                # attached form SETS the exec path and carries on. Treating the
                # two alike would have let `git --exec-path=/x push --force`
                # past this guard, which main refuses today; the corpus has no
                # instance of the attached form, so only predicting the case
                # found it. An attached spelling falls through to the closed
                # world below and is refused — an over-block on a form nobody
                # types, in the safe direction.
                return False, ""
            if not value_attached and name in spec.value_flags:
                # The SEPARATE form: the value is the next token, skipped unread for
                # the same reason an attached one is — UNLESS it is only the head of
                # a split word, in which case skipping it lands the walk on that
                # word's tail and every position after is wrong (:func:`_word_continues`).
                if i + 1 < len(argv) and _word_continues(argv[i + 1]):
                    return True, ""
                i += 2
                continue
            if spec.closed_world and name not in spec.value_flags and name not in spec.valueless:
                # THE INVERSION. Readable, and still unclassified — so whether it
                # eats the next token is unknown, and so is which word the verb is.
                return True, name
            i += 1
            continue
        if not _word_is_literal(tok):
            return True, ""  # the verb itself
        if tok in groups:
            groups = frozenset()  # a group name: the NEXT bare word is the verb
            i += 1
            continue
        return False, ""  # the verb, read plainly
    # Ran out of words before the verb was complete — nothing to hide.
    return False, ""


def _dispatcher_verb_unresolved(seg: Segment) -> bool:
    """The narrower half of :attr:`Segment.verb_unresolved`: the PROGRAM resolved,
    and it is one whose first words select the operation — but those words did not.

    This is the half a guard may act on WITHOUT first looking for the operation's
    name in the raw text, because here that name is exactly what is missing. The
    other half — the program itself unreadable — is recorded on the Segment and
    deliberately NOT reported as a blind spot; the measurement that decided that,
    and the residual it leaves, are written out beside
    :data:`_BLIND_UNRESOLVED_VERB`.
    """
    return bool(seg.verb_unresolved and seg.argv and _basename(seg.argv[0]) in _VERB_DISPATCHERS)


def _locale_reading(
    src: str, tokens: list[str], argv: list[str], carried_open: int, env_depth: int
) -> tuple[str, str]:
    """``(program, script)``: what ``src`` runs with its ``$"..."`` locale quoting
    read as plain double quotes, where that differs from what ``argv`` resolved.

    ``program`` is the literal name that reading runs when it is not the one
    ``argv`` resolved; ``script`` is the script that reading hands a shell in
    ``_NESTED`` when it is not the one the parse found (a locale-quoted script, or a
    locale-quoted ``-c``). Each is ``""`` otherwise, which is the common answer:
    locale quoting in an argument, a wrapper's value, the directory part of a path,
    inside a plain-quoted script or in a shell's positional arguments leaves both
    where they were. The comparison is between two runs of the SAME wrapper walk and
    the same ``_nested_script`` rather than a test of ``argv[0]``, so a locale-quoted
    wrapper word or wrapper option, which moves the walk onto a different program,
    is seen too.

    Both are candidates only (see :data:`_BLIND_LOCALE_PROGRAM` and
    :data:`_BLIND_LOCALE_SCRIPT`): nothing here feeds ``exe`` or ``argv``, and the
    script is never parsed. A second reading that still names its program with an
    expansion gives no ``program`` and stays the unreported half described beside
    :data:`_ALL_BLIND_SPOTS`.

    A body the parse rebuilds from tokens (a case arm, a function body, a
    ``coproc`` command: :func:`_embedded_commands`) is read the same way, one level
    down: the tokens it is rebuilt from have already lost the quoting, so the inner
    parse can never see it, and the segment itself resolves to the construct. The
    plain reading's body is compared with the parse's body through the same walk,
    and what it runs is this segment's candidate. ``tokens`` is the segment's own
    tokenization, the one the parse rebuilds its body from.

    COST: one walk for the openers, one join, one more tokenization and wrapper walk
    of this segment, and two ``_nested_script`` walks of an argv, whatever the number
    of openers; for a rebuilt body, the same again per level, at most
    ``MAX_SUBSTITUTION_DEPTH`` levels, the bound the parse itself descends to.
    Linear in the segment, and the caller skips it for a segment with no ``$"`` in
    it. Nothing here loops over the openers to re-read the text.
    """
    openers = _locale_openers(src)
    if not openers:
        return "", ""
    plain = "".join(
        src[a + 1 : b] for a, b in zip([-1, *openers], [*openers, len(src)], strict=True)
    )
    return _plain_reading(_argv(plain), tokens, argv, carried_open, env_depth, 0)


def _plain_reading(
    plain_tokens: list[str],
    tokens: list[str],
    argv: list[str],
    carried_open: int,
    env_depth: int,
    level: int,
) -> tuple[str, str]:
    """:func:`_locale_reading` for an already plain tokenization ``plain_tokens``,
    against the parse's ``tokens`` and the ``argv`` it resolved them to."""
    if level < MAX_SUBSTITUTION_DEPTH:
        # A rebuilt body first: the segment itself resolves to the construct
        # (`case`, `f()`, `coproc`), which the plain reading leaves where it was.
        rebuilt = _embedded_commands(tokens)
        for k, body in enumerate(_embedded_commands(plain_tokens)):
            parsed = rebuilt[k] if k < len(rebuilt) else ""
            if body == parsed:
                continue
            inner = _argv(parsed) if parsed else []
            found = _plain_reading(
                _argv(body),
                inner,
                _strip_wrappers(inner, 0, _env=_EnvSplitState(depth=env_depth)),
                0,
                env_depth,
                level + 1,
            )
            if found != ("", ""):
                return found
    words = _strip_wrappers(plain_tokens, carried_open, _env=_EnvSplitState(depth=env_depth))
    name = _basename(words[0]) if words else ""
    resolved = _basename(argv[0]) if argv else ""
    program = name
    if not name or not _word_is_literal(name) or name == resolved:
        program = ""
    script = ""
    if name in _NESTED:
        script = _nested_script(words, name)
        if script and resolved in _NESTED and script == _nested_script(argv, resolved):
            script = ""
    return program, script


def analyze(command: str) -> list[Segment]:
    """Parse a Bash command into executed Segments (nested scripts flattened).

    Each Segment reports the resolved executable basename, its argv (wrappers
    and env-assignments stripped), and whether a ``# review-override`` comment
    is bound to that segment. ``bash -c 'script'`` is recursed into so the inner
    commands are surfaced (the parent's override propagates to them).

    The descent stops at :data:`MAX_SUBSTITUTION_DEPTH`, which is a SECURITY bound
    rather than a performance one — see the constant. A DEPTH-truncated parse returns
    the segments it DID resolve, so this signature and its result are unchanged for
    every caller that does not care.

    THE OTHER BOUND BEHAVES DIFFERENTLY, and this docstring used to omit it entirely
    while asserting the depth bound's behaviour as if it were the whole story. Over
    :data:`MAX_COMMAND_CHARS` this returns NO segments at all, silently — not a prefix,
    not what it managed to reach, nothing. The two bounds are therefore NOT
    interchangeable in any argument about what a caller sees, which is exactly the axis
    the exemptions in ``_BARE_ANALYZE_ALLOWED`` reason on.

    A caller that must not be BLIND wants :func:`analyze_checked`, which returns the
    same segments plus WHY they might be incomplete, from the same single parse. That
    exists for the reason :func:`untokenizable` does: this return value cannot
    distinguish "found nothing" from "stopped looking", and a guard that conflates
    the two fails OPEN.
    """
    return _analyze_bounded(command).segments


@dataclass
class _AnalysisResult:
    segments: list[Segment]
    bound_reason: str | None
    diagnostic: BlindSpot | None
    structural_incomplete: bool
    decision_text: str
    heredoc_incomplete: bool
    boundary_unproven: bool = False  # see _segment_unproven; applied at depth 0 only


def _analyze_bounded(
    command: str, *, _depth: int = 0, _decision_text: str | None = None,
    _origin: tuple[_HeredocLines, int] | None = None,
    _in_substitution: bool = False,
    _policy=None,
    _scope: tuple[int, ...] = (),
    _ancestors: tuple[tuple[str, str | None], ...] = (),
    _kind: str = "root",
    _env_depth: int = 0,
    _added_work: list[int] | None = None,
    _in_added: bool = False,
    _carried_work: list[int] | None = None,
    _carried_by: str = "",
) -> _AnalysisResult:
    """Parse once, retaining diagnostics and structural facts from every visited level.

    ``_added_work`` is ``[used, budget]``, shared by every level of one parse: the
    characters descended into through a substitution body the legacy scan does not
    find (see :func:`_substitution_spans`), or anywhere beneath one. The legacy
    descents are never counted, so a command the legacy scan reads costs what it
    did. Past the budget the parse stops descending and reports the over-nested
    bound, the same fail-closed signal as the depth bound. The budget is two passes
    over the command: a real missed substitution, and one more level inside it, fit,
    while a crafted command that stacks bodies level on level would multiply the work
    (MEASURED 2026-11-10, ``analyze_checked`` on crafted commands near the length
    cap: 6.28s against 0.73s on main without this budget, at most 1.45s against
    1.00s with it). The cost is that a chain of nested substitutions whose bodies
    add up to more than twice the command, behind a quote only the legacy scan
    misreads, is refused as over-nested (measured: six levels at 70 characters).

    ``_carried_work`` is the same kind of ``[used, budget]`` pair for launcher
    payloads (:func:`_launcher_payloads`), kept SEPARATE so a payload can never
    starve a substitution descent main performed. Unlike the bound above, a
    payload past it is simply not opened: a launcher payload is extra sight, so
    losing it costs only what main never saw (#2997)."""
    if _added_work is None:
        _added_work = [0, 2 * len(command)]
    if _carried_work is None:
        # ONE pass over the command. MEASURED at the length cap (push guard, whole
        # hook): twice the command allowed nested launchers to reach 5.9 s against
        # main's 1.9 s; once, 4.4 s, inside the 10 s kill. The rest of the cost is a
        # payload's substitutions being read twice (tracked as a follow-up issue).
        # A floor, so a SHORT command's nested launchers still open: at 1x a short
        # outer payload used up nearly the whole budget and the inner one was dropped
        # (`find . -exec busybox sh -c 'git status' \;`). The floor costs nothing at
        # the length cap, where the measured worst case lives.
        _carried_work = [0, max(len(command), _CARRIED_WORK_FLOOR)]
    # Past the cap, parse NOTHING. Not a prefix: truncating a command mid-string flips
    # the quoting state for everything after the cut, so a prefix parse is not a
    # partial answer, it is a confidently wrong one — and the guards match on the
    # resolved exe and argv. An empty list plus the reason is the honest result, and
    # every consumer that must not be blind is already asking for the reason.
    if _depth == 0 and len(command) > MAX_COMMAND_CHARS:
        return _AnalysisResult([], "length", _BLIND_OVER_LONG, False, command, False)
    proven_line = -1  # the end of the line whose here-doc body was proven and excised
    if _depth == 0:
        excised = excise_data_heredoc(command)
        if excised is not None:
            command = excised[0]
            proven_line = command.find("\n")
    if _depth == 0 or _decision_text is None:
        _decision_text = command
    out: list[Segment] = []
    truncated = False
    # Accepted residue: complex inert heredoc prefixes outside the canonical
    # proof below can be refused despite valid Bash; no broader grammar here.
    structural_incomplete = _depth > 0 and _raw_untokenizable(command)
    continuation = has_continuation(command)
    built_escape = has_built_escape(command)
    bash53_substitution = has_bash53_substitution(command)
    # The newlines this parse split on, from the SAME parse, so the here-doc check
    # compares bash's body boundary against this parse rather than a second model.
    splits: list[int] = []
    openers: list[int] = []
    starts: list[int] = []
    ranges: list[tuple[int, int, bool]] = []
    targets = [] if _policy is not None else None
    parsed = parse_segments(command, _splits=splits, _openers=openers, _starts=starts,
                            _ranges=ranges, _targets=targets)
    visible_ranges = iter((b, e) for b, e, visible in ranges if visible)
    # Process substitution bodies, read in this level's text: parse_segments drops
    # the `<`/`>` and leaves `(body)` in raw, where it reads as a word.
    process_spans = _process_substitution_spans(command) if "(" in command else []
    level_spans: list[tuple[int, int]] | None = None
    for begin, end, visible in ranges if _policy is not None else ():
        redirections = tuple((op, target) for at, op, target in targets if begin <= at < end)
        if not visible and redirections:
            _policy.append(PolicySegment("", [], False, "", depth=_depth,
                position=_scope + (begin,), targets=redirections, ancestors=_ancestors))
    # The text the here-doc check reads bodies in: the outermost text this command is
    # a plain slice of, so a body any extraction cut short is read where it really
    # ends. Indexed only if some opener needs it.
    here = _origin if _origin is not None else (_HeredocLines(command), 0)
    # The excised opener is a proven data here-doc whose body is gone from the text,
    # so it would read as unterminated. Its line holds no other opener (the excision's
    # grammar admits none).
    openers = [o for o in openers if o > proven_line]
    inert: list[bool] = []
    bodies: list[tuple[int, int, int]] = []
    carried = False
    try:
        reports = _heredoc_hidden_suffixes(
            command, splits, openers, here, _in_substitution, inert, bodies
        )
        heredoc = bool(reports)
        carried = any(reason == "carried" for _, reason, _ in reports)
    except Exception:  # noqa: BLE001 — never raise inside the parse; unread is reported
        heredoc = True
    data_lines = _trusted_bodies(command, bodies)
    body_starts = [b0 for b0, _ in data_lines]
    escapes_modelled = "#" not in command  # parse_segments' own switch for this text
    # Only the canonical traversal's whole-fragment proof grants relief. An empty
    # report list is NOT proof; decoded scripts never inherit an outer proof.
    structural_incomplete = structural_incomplete and not inert
    structural_message = structural_incomplete and not carried
    # Subshells opened and not yet closed by earlier segments of this command. A
    # `(` opener counts; a `)` closer (bare or glued) at the end of a segment
    # closes. Counted on the segment SOURCE text outside quotes and comments, so a
    # paren inside a quoted argument is never mistaken for a subshell.
    carried_open = 0
    # A boundary the legacy scans may have misread (_segment_unproven). This
    # fragment's own whole-body proof clears it; nothing else does, and a proof in a
    # nested fragment never reaches this one.
    boundary_unproven = False
    for seg, start in zip(parsed, starts, strict=True):
        raw = seg.raw
        override = _has_trailing_override(raw)
        # argv is tokenized from the redirect-STRIPPED source, so a redirect target
        # (incl. an expansion one) can never become argv[1] and spoof the subcommand.
        tokens = _argv(seg.argv_src)
        contexts = [] if _policy is not None else None
        env_state = _EnvSplitState(depth=_depth + _env_depth)
        argv = _strip_wrappers(tokens, carried_open, _contexts=contexts, _env=env_state)
        structural_incomplete = structural_incomplete or env_state.unresolved
        structural_message = structural_message or env_state.unresolved
        if not boundary_unproven and not inert:
            # Bodies are disjoint and ordered, so a bisect finds the one that could
            # hold this segment: linear overall, not segments x bodies (a hook killed
            # by its clock permits).
            k = _bisect_right(body_starts, start) - 1
            in_body = k >= 0 and start < data_lines[k][1]
            if not in_body and _segment_unproven(raw, escapes_modelled):
                boundary_unproven = True
        truncated = truncated or env_state.exhausted
        # Before `carried_open` moves on: the second reading walks the same wrappers.
        locale_program, locale_script = (
            _locale_reading(seg.argv_src, tokens, argv, carried_open, _depth + _env_depth)
            if '$"' in seg.argv_src
            else ("", "")
        )
        carried_open = max(0, carried_open + _net_subshell_depth(seg.argv_src))
        exe = _basename(argv[0]) if argv else ""
        out.append(
            Segment(
                exe=exe,
                argv=argv,
                override=override,
                raw=raw,
                redirects=list(seg.redirects),
                verb_unresolved=_verb_unresolved(argv),
                locale_program=locale_program,
                locale_script=locale_script,
                carried_by=_carried_by,
            )
        )
        begin, end = next(visible_ranges)
        launcher_segment = out[-1]
        if _policy is not None:
            _policy.append(PolicySegment(**(vars(out[-1]) | {"depth": _depth}),
                position=_scope + (begin,),
                targets=tuple((op, target) for at, op, target in targets if begin <= at < end),
                contexts=tuple(contexts), ancestors=_ancestors, scope_kind=_kind))
        # (script, origin, is a substitution body): a substitution body keeps where it
        # was cut from, so the here-doc check reads a body the cut ended early in the
        # text it came from.
        nested: list[tuple[str, tuple[_HeredocLines, int] | None, bool, str]] = []
        if exe in _NESTED:
            script = _nested_script(argv, exe)
            if script:
                # Decoded, `\$` and `` \` `` are escapes the nested scan does not model.
                boundary_unproven = boundary_unproven or "\\$" in script or "\\`" in script
                nested.append((script, None, False, "shell"))

        nested.extend(
            (script, None, False, "embedded") for script in _embedded_commands(_argv(seg.argv_src))
        )
        # A launcher's payload, read as its own command (#2997). Index -> (launcher,
        # runs elsewhere). A payload only ever ADDS segments: every way it can fail
        # (too many, over budget, too deep, or unreadable in its own parse below)
        # drops THAT payload and nothing else, so no guard loses a typed segment
        # main showed it. The push guard refuses a launcher that names a gated
        # operation and yielded none, so a dropped payload is not a way past it.
        # Opened only from a REAL tokenization: on `_argv`'s naive fallback the
        # words keep their quotes (MEASURED: one corpus command went blind that way).
        carried_info: dict[int, tuple[str, bool]] = {}
        payloads = _launcher_payloads(argv)
        if payloads:
            try:
                shlex.split(_strip_trailing_comment(_decode_escape_free_ansi_c(seg.argv_src)))
            except ValueError:
                payloads = []
                launcher_segment.dropped = (raw,)
        # Rows marked None are kept unread on `dropped` (their opened twin, if
        # any, is a separate row); the payload limit counts opened rows only.
        unread = tuple(p for p, _, elsewhere in payloads if elsewhere is None)
        payloads = [row for row in payloads if row[2] is not None]
        if len(payloads) > LAUNCHER_PAYLOAD_LIMIT:
            launcher_segment.dropped += tuple(p for p, _, _ in payloads)
            payloads = []
        if unread:
            launcher_segment.dropped += unread
        for payload, launcher, elsewhere in payloads:
            carried_info[len(nested)] = (launcher, elsewhere)
            nested.append((payload, None, False, "carried"))
        spans, legacy_spans = _substitution_span_sets(raw)
        if spans:
            if command.startswith(raw, start):
                # raw is a plain slice: read its bodies in the outermost text
                source, offset = here[0], here[1] + start
            else:
                source, offset = _HeredocLines(raw), 0  # a redirect rewrote raw
            added_from = len(nested)
            added = {
                added_from + k for k, span in enumerate(spans) if span not in legacy_spans
            }
            nested.extend((raw[a:b], (source, offset + a), True, "substitution") for a, b in spans)
        else:
            added = set()
        # Bash runs a process substitution's body; the legacy scan never saw one, so
        # each is added work.
        for a, b in process_spans:
            if begin <= a < end:
                added.add(len(nested))
                nested.append((command[a:b], (here[0], here[1] + a), True, "substitution"))
        # A redirect rewrote raw, so its bodies lost the `<`/`>` of any process
        # substitution inside them (`$(cat <(…))` reached the next level as
        # `cat  (…)`). Read the same bodies again in this level's own text.
        if not command.startswith(raw, start) and "(" in raw:
            if level_spans is None:
                level_spans = _substitution_spans(command)
            cut = {raw[a:b] for a, b in spans}
            for a, b in level_spans:
                body = command[a:b]
                if begin <= a < end and body not in cut and ("<(" in body or ">(" in body):
                    added.add(len(nested))
                    nested.append((command[a:b], (here[0], here[1] + a), True, "substitution"))
        if not nested:
            continue
        # Past the bound, STOP DESCENDING — and SAY SO. Every scanner below runs
        # again on near-identical text at each level (MEASURED: a character at the
        # centre of a depth-48 command is scanned 293 times by six full-text
        # scanners), so cost is length x depth and a guard runs out of clock. Depth 0
        # is unaffected by construction, which is what keeps `[s.raw for s in
        # analyze(cmd) if s.depth == 0] == split_segments(cmd)` byte-identical for
        # the cwd consumers.
        for nested_index, (script, origin, in_substitution, kind) in enumerate(nested):
            env_depth = _env_depth + (0 if in_substitution else env_state.used)
            is_payload = nested_index in carried_info
            if _depth + env_depth >= MAX_SUBSTITUTION_DEPTH:
                if is_payload:
                    launcher_segment.dropped += (script,)
                else:
                    truncated = True
                continue
            in_added = _in_added or nested_index in added
            if is_payload:
                # Charged to its OWN budget, and its whole subtree (the payload's own
                # substitutions and shells) runs on that budget too, so a payload can
                # never starve a descent main performed (`_added_work` below).
                if _carried_work[0] + len(script) > _carried_work[1]:
                    launcher_segment.dropped += (script,)
                    continue
                _carried_work[0] += len(script)
                policy_mark = len(_policy) if _policy is not None else 0
            elif in_added:
                # Charged only when performed: the descent that would cross the
                # budget is refused, so the work done never exceeds it.
                if _added_work[0] + len(script) > _added_work[1]:
                    truncated = True
                    continue
                _added_work[0] += len(script)
            inner = _analyze_bounded(
                script, _depth=_depth + 1, _decision_text=_decision_text,
                _origin=origin, _in_substitution=in_substitution,
                _policy=_policy, _scope=_scope + (begin, nested_index),
                _ancestors=_ancestors + (() if in_substitution else tuple(contexts or ()))
                # A payload run in another directory: the guards that track a
                # directory read any unrecognised fact as "directory unknown".
                + ((("launcher", carried_info[nested_index][0]),)
                   if carried_info.get(nested_index, ("", False))[1] else ()),
                _kind=kind,
                _env_depth=env_depth,
                _added_work=_carried_work if is_payload else _added_work,
                _in_added=in_added,
                _carried_work=_carried_work,
                _carried_by=carried_info[nested_index][0] if is_payload else _carried_by,
            )
            if is_payload and (
                inner.diagnostic is not None
                or inner.bound_reason is not None
                or inner.structural_incomplete
                or inner.heredoc_incomplete
                or inner.boundary_unproven
                or any(_dispatcher_verb_unresolved(s) for s in inner.segments)
            ):
                # An unreadable payload is dropped whole, with the policy rows its
                # parse appended; none of its flags reach this command's verdict.
                if _policy is not None:
                    del _policy[policy_mark:]
                launcher_segment.dropped += (script,)
                continue
            truncated = truncated or inner.bound_reason == "depth"
            heredoc = heredoc or inner.heredoc_incomplete
            structural_incomplete = structural_incomplete or inner.structural_incomplete
            structural_message = structural_message or inner.diagnostic is _BLIND_STRUCTURAL
            continuation = continuation or inner.diagnostic is _BLIND_CONTINUATION
            built_escape = built_escape or inner.diagnostic is _BLIND_BUILT_ESCAPE
            bash53_substitution = bash53_substitution or inner.diagnostic is _BLIND_BASH53_SUBSTITUTION
            boundary_unproven = boundary_unproven or inner.boundary_unproven
            for inner_segment in inner.segments:
                # `replace`, never a field-by-field rebuild: a field the rebuild
                # forgot was silently reset here (MEASURED: `dropped` was, which hid a
                # payload dropped inside a nested launcher from the push gate).
                out.append(
                    replace(
                        inner_segment,
                        override=override or inner_segment.override,
                        depth=inner_segment.depth + 1,
                    )
                )
    # No length re-check here: at depth 0 the over-long raw command returned
    # above, and the decision text (the excised command) is never longer.
    bound_reason = "depth" if truncated else None
    root_untokenizable = _depth == 0 and _raw_untokenizable(_decision_text)
    hidden = [segment for segment in out if _dispatcher_verb_unresolved(segment)]
    if bound_reason == "depth":
        diagnostic = _BLIND_OVER_NESTED
    elif continuation:
        diagnostic = _BLIND_CONTINUATION
    elif built_escape:
        diagnostic = _BLIND_BUILT_ESCAPE
    elif bash53_substitution:
        diagnostic = _BLIND_BASH53_SUBSTITUTION
    elif structural_message:
        diagnostic = _BLIND_STRUCTURAL
    elif root_untokenizable:
        diagnostic = _BLIND_UNTOKENIZABLE
    elif heredoc:
        diagnostic = _BLIND_HEREDOC_BODY
    elif hidden and any(_unclassified_global(segment.argv) for segment in hidden):
        diagnostic = _BLIND_UNCLASSIFIED_OPTION
    elif hidden:
        diagnostic = _BLIND_UNRESOLVED_VERB
    elif any(segment.locale_program for segment in out):
        # Below every other cause, so a command that already had one keeps it.
        diagnostic = _BLIND_LOCALE_PROGRAM
    elif any(segment.locale_script for segment in out):
        diagnostic = _BLIND_LOCALE_SCRIPT
    else:
        diagnostic = None
    # An unproven boundary withholds the parse, but only where nothing above already
    # spoke: every existing cause keeps its class and rank, including the
    # untokenizable one the discard guard exempts by measured decision.
    if (
        _depth == 0
        and boundary_unproven
        and (
            diagnostic is None
            or diagnostic
            in (
                _BLIND_UNRESOLVED_VERB,
                _BLIND_UNCLASSIFIED_OPTION,
                _BLIND_LOCALE_PROGRAM,
                _BLIND_LOCALE_SCRIPT,
            )
        )
    ):
        diagnostic = _BLIND_STRUCTURAL
        structural_incomplete = True
    return _AnalysisResult(
        out, bound_reason, diagnostic, structural_incomplete, _decision_text, heredoc,
        boundary_unproven,
    )


#: The console entry points pytest ships. Both spellings run the same suite.
_PYTEST_NAMES = frozenset({"pytest", "py.test"})


def is_pytest_invocation(seg: Segment) -> bool:
    """Whether a parsed Segment IS a pytest run (not a mere textual mention).

    True for the ``pytest`` entrypoint (``pytest …``, ``/venv/bin/pytest …``) or a
    python interpreter invoked with ``-m pytest``. Because ``analyze`` splits
    quote-aware, a ``|pytest`` inside a quoted argument — e.g. ``grep 'a|pytest' f``
    — is NOT a pytest segment here, unlike a raw-regex scan of the command string.
    """
    if _basename(seg.exe) in _PYTEST_NAMES:
        return True
    if seg.exe.startswith("python"):
        argv = seg.argv
        i = 1
        while i < len(argv):
            tok = argv[i]
            if tok == "-m":  # `python -m pytest …`
                return i + 1 < len(argv) and argv[i + 1] in _PYTEST_NAMES
            if tok in ("-c", "-W", "-X"):  # flags that consume the next token
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            # First non-flag = the program python runs. Only a pytest console-script
            # entrypoint (a /path/.../pytest) is a pytest run; `python script.py …`
            # is NOT, even if `-m pytest` appears later as the SCRIPT's own args.
            return "/" in tok and _basename(tok) in _PYTEST_NAMES
    return False


def command_runs_pytest(command: str) -> bool:
    """Whether any executed segment of ``command`` is a pytest run (quote-aware)."""
    try:
        return any(is_pytest_invocation(s) for s in analyze(command))
    except Exception:
        return False  # parse failure → fail open (a convenience check, never a gate)


def _substitutions(text: str) -> list[str]:
    """Command-substitution bodies — ``$(…)`` and ``` `…` ``` — which also run.

    Only single-quoted spans block substitution (``$()`` still expands inside
    double quotes). A ``$()`` body is bounded QUOTE/ESCAPE/NESTING-aware via the
    shared ``_command_sub_end`` — a ``)`` inside a quoted operand of the body is
    DATA, so the body is extracted to its TRUE close (the same scanner the redirect-
    target boundary uses, so the two never disagree on where a ``$()`` ends).
    Best-effort: exotic forms (process substitution ``<(…)``, which
    :func:`_process_substitution_spans` reads instead, ANSI-C ``$'…'``
    scripts, shell aliases/functions) are NOT parsed —
    this guard is an approval/friction layer, not a sandbox, and fails toward
    over-matching on the common forms rather than pretending to cover every shell
    construct.
    """
    return [text[a:b] for a, b in _substitution_spans(text)]


def _substitution_spans(text: str) -> list[tuple[int, int]]:
    """:func:`_substitutions` as ``(start, end)`` offsets of each body in ``text``, so
    the here-doc check can read a body the extraction cut against the text it was
    cut from.

    The union of two readings, so extraction never shrinks below the legacy scan:
    :func:`_legacy_substitution_spans` tracks single quotes only, so an apostrophe
    inside ``"don't"`` or an escaped one (``\\'``, ``$'it\\'s'``) opened a span bash
    never sees and every substitution after it went unseen.
    :func:`_quoted_substitution_spans` follows bash's quoting. A body either reading
    finds is extracted.
    """
    return _substitution_span_sets(text)[0]


def _substitution_span_sets(text: str) -> tuple[list[tuple[int, int]], set[tuple[int, int]]]:
    """The union :func:`_substitution_spans` returns, and the legacy spans within it."""
    legacy = set(_legacy_substitution_spans(text))
    return sorted(legacy | set(_quoted_substitution_spans(text))), legacy


def _process_substitution_spans(text: str) -> list[tuple[int, int]]:
    """Bodies of ``<(…)`` and ``>(…)`` outside quotes, which bash runs. Read generously:
    a ``(`` after an unquoted ``<`` or ``>`` counts even where bash would reject the
    line, since reading too much only over-blocks (a ``<(`` in a ``#`` comment is read
    too, as the ``$(`` scan reads one)."""
    return _quoted_substitution_spans(text, process=True)


def _quoted_substitution_spans(text: str, *, process: bool = False) -> list[tuple[int, int]]:
    """Substitution bodies under bash's quoting: single quotes block expansion, double
    quotes do not, and a backslash escapes the next character outside single quotes
    (inside ``$'…'`` too, where ``\\'`` does not close the span). With ``process``,
    the bodies of ``<(…)`` and ``>(…)`` instead, outside quotes only; ``$(…)`` and
    backtick bodies are then skipped whole, as their own level reads them."""
    subs: list[tuple[int, int]] = []
    i, n = 0, len(text)
    quote: str | None = None  # "'", '"' or "$'" (ANSI-C)
    while i < n:
        c = text[i]
        if quote == "'":
            if c == "'":
                quote = None
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if quote == "$'":
            if c == "'":
                quote = None
            i += 1
            continue
        if quote is None and c == "'":
            quote = "'"
            i += 1
            continue
        if quote is None and c == "$" and text.startswith("$'", i):
            quote = "$'"
            i += 2
            continue
        if c == '"':
            quote = None if quote == '"' else '"'
            i += 1
            continue
        if process and quote is None and c in "<>" and i + 1 < n and text[i + 1] == "(":
            end = _command_sub_end(text, i, n)
            subs.append((i + 2, end - 1))
            i = end
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "(":
            end = _command_sub_end(text, i, n)
            if process:
                i = end
                continue
            # Cut as the legacy scan cuts (an unterminated body loses its last
            # character), so the two readings agree on every body they both find.
            # An unclosed `$(` is a syntax error to bash, which runs none of it.
            subs.append((i + 2, end - 1))
            i = end
            continue
        if c == "`":
            j = text.find("`", i + 1)
            if j != -1:
                if not process:
                    subs.append((i + 1, j))
                i = j + 1
                continue
        i += 1
    return subs


def _legacy_substitution_spans(text: str) -> list[tuple[int, int]]:
    """The original scan: only single quotes block extraction."""
    subs: list[tuple[int, int]] = []
    i, n = 0, len(text)
    in_sq = False
    while i < n:
        c = text[i]
        if in_sq:
            if c == "'":
                in_sq = False
            i += 1
            continue
        if c == "'":
            in_sq = True
            i += 1
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "(":
            end = _command_sub_end(text, i, n)  # index past matching ')'
            subs.append((i + 2, end - 1))  # body between $( and )
            i = end
            continue
        if c == "`":
            j = text.find("`", i + 1)
            if j != -1:
                subs.append((i + 1, j))
                i = j + 1
                continue
        i += 1
    return subs


def _nested_script(argv: list[str], interpreter: str) -> str:
    """The script string passed to an interpreter's ``-c``, else ''.

    Stops at ``--`` and a lone ``-``, which end option processing. A combined
    option is accepted only when every letter is valid for this interpreter;
    ``bash -cz`` is rejected by Bash and does not run a script.
    """
    allowed = _C_BUNDLE_OPTIONS[interpreter]
    takes_value = _C_VALUE_TAKING.get(interpreter, _C_VALUE_TAKING_DEFAULT)

    # No-exec is ONE left-to-right scan over the whole option list, not a
    # property of the `-c` bundle. MEASURED across the selector (bash 5.2):
    # `-n -c +n CMD` RUNS, `-n -c -n CMD` does not, `-o noexec -c +o noexec CMD`
    # RUNS, `-D -c +D CMD` does not. So state carries in BOTH directions and the
    # last occurrence wins, while `D` is sticky. Tracking it only on the bundle
    # that carries `c` ignored every option before it: `bash -n -c CMD` parses
    # and runs NOTHING, and was reported as an executed command — a false block
    # on an inert invocation (PR #2112).
    state_noexec = False  # `-n` / `-o noexec`, cleared by the `+` forms
    sticky_noexec = False  # `D`, either sign, never cleared

    skip_value = False
    for i, tok in enumerate(argv[1:], 1):
        if skip_value:
            # The value of `--rcfile` / `--init-file` is a FILE NAME, whatever
            # it looks like: `bash --rcfile +c --norc -c CMD` runs CMD. Reading
            # that `+c` as the selector (now that `+c` selects, #2218) resolved
            # no script at all and hid CMD from every guard (Codex, PR #4383).
            skip_value = False
            continue
        # A LONE `+` IS NOT A TERMINATOR HERE, and treating it as one is a
        # BYPASS. `-` and `--` really do end option processing, so the next
        # token is the command and there is no `-c` script to find. `+` does
        # not: the shell reads it as an empty option bundle, skips it, and
        # keeps parsing — so `bash + -c CMD` runs CMD. MEASURED against the
        # installed bash and dash: both print the payload at exit 0, while
        # breaking here made `_nested_script` abandon an argv the shell really
        # runs and every segment-based guard went blind to it.
        #
        # `+` WAS in this set, added with `-`/`--` to answer a review finding
        # about the lone-hyphen case; the hyphen half was right and the plus
        # half was not. The same holds AFTER the selector: `_first_operand`
        # skips a lone `+` too (#2218).
        if tok in {"-", "--"}:
            break
        if not (tok[:1] in ("-", "+") and len(tok) > 1):
            continue
        if tok.startswith("--") and tok != "--":
            # A GNU LONG OPTION IS NOT A SHORT BUNDLE, and treating it as one
            # is a bypass. `tok[1:]` makes `--posix` the pseudo-bundle
            # `-posix`, whose leading `-` is in no allowlist, so the validity
            # test below reads it as "the shell refuses this invocation" and
            # abandons an argv bash really runs. MEASURED over a 58-shape
            # token-form sweep against the installed bash: EIGHT long options
            # (`--posix --login --noprofile --noediting --verbose --debugger
            # --pretty-print`, and `--init-file VALUE`) executed their `-c`
            # payload while the parser reported no nested command at all.
            #
            # Skipping is the deliberately crude answer. Classifying them needs
            # a per-interpreter long-option table WITH value arity — the
            # treadmill `_RUN_CARRIER_VALUE_FLAGS` and the `sudo -S` note
            # already refused twice — and getting arity wrong there consumes
            # the command word, which is the same bypass one layer over. The
            # cost of skipping is a false block on the few long options that
            # suppress execution (`--help`, `--dump-strings`): an invocation
            # that runs nothing, reported as though it might, which is the
            # direction this module's own docstring says to err in.
            #
            # The one exception is ARITY, and only where it is measured: the
            # two bash long options that take a value consume the next word
            # (`_LONG_OPTIONS_WITH_VALUE`), so that word is never read as an
            # option bundle, a terminator or the selector.
            skip_value = tok in _LONG_OPTIONS_WITH_VALUE
            continue

        options = tok[1:]
        if "c" not in options:
            # A bundle that does not select the script still carries option
            # state, and an invalid one makes the shell refuse the whole
            # invocation.
            #
            # The SIGN of a bundle does not decide whether it selects: `+c`
            # selects exactly like `-c` (#2218). MEASURED on bash 5.2 and dash
            # across 2,256 argv shapes per shell: every shape whose bundle is
            # `+c`, `+cn`, `+nc`, `+cx`, `+xc` or `+ce` runs its operand, and
            # those were the ONLY misses this scan had. So the selector test
            # reads the letter, and the sign only decides what the bundle's
            # OTHER letters do to the no-exec state.
            if not set(options) - takes_value <= allowed:
                return ""  # the shell refuses this invocation; nothing runs
            n_values = sum(1 for ch in options if ch in takes_value)
            values = argv[i + 1 : i + 1 + n_values]
            if set(options) & _C_NO_EXEC_ACTION_LETTERS:
                sticky_noexec = True
            if set(options) & _C_NO_EXEC_STATE_LETTERS or any(
                v in _C_NO_EXEC_OPTION_VALUES for v in values
            ):
                state_noexec = tok[0] == "-"
            continue

        # A value-taking letter ANYWHERE in the bundle consumes the next token,
        # so the script comes after it. Position-independent on purpose: the
        # original test only looked one character either side of `c`, so
        # `-cxo pipefail` and `-oxc pipefail` fell through to the no-value path
        # and `pipefail` was read as the script. MEASURED: bash runs both.
        # Multiplicity matters too: EVERY occurrence of a value-taking letter
        # consumes a token (`bash -coo pipefail errexit CMD` runs CMD).
        n_values = sum(1 for ch in options if ch in takes_value)
        if not set(options) - takes_value <= allowed:
            continue
        # The bundle carrying `-c` can itself suppress execution: `bash -cn CMD`
        # parses CMD and runs nothing. It folds into the same running state as
        # every other bundle rather than short-circuiting, because a LATER `+n`
        # can still clear it (`bash -cn +n CMD` runs).
        if set(options) & _C_NO_EXEC_ACTION_LETTERS:
            sticky_noexec = True
        if set(options) & _C_NO_EXEC_STATE_LETTERS or any(
            v in _C_NO_EXEC_OPTION_VALUES
            for v in argv[i + 1 : i + 1 + n_values]
        ):
            # The sign decides, as in every other bundle: `-cn CMD` parses and
            # runs nothing, `+cn CMD` RUNS (MEASURED, bash and dash) because
            # `+n` clears no-exec. Setting it unconditionally here would hide
            # a command that runs now that `+` bundles reach this branch.
            state_noexec = tok[0] == "-"
        start = i + 1 + n_values

        # ONCE A VALID `-c` BUNDLE OWNS SELECTION, its resolution is final.
        # Resuming the outer scan let a LATER `-c` be read as a fresh command
        # selector: `bash -c -z -c CMD` is rejected by bash and runs nothing,
        # but the second `-c` was then treated as the real one and CMD reported.
        # The first `-c` decides, and if its operand cannot be resolved the
        # answer is "nothing", not "keep looking".
        found, script, state_noexec, sticky_noexec = _first_operand(
            argv,
            start,
            allowed,
            takes_value,
            state_noexec,
            sticky_noexec,
            plus_ends_options=interpreter in _LONE_PLUS_ENDS_OPTIONS,
        )
        if not found or state_noexec or sticky_noexec:
            return ""
        return script

    return ""


def _first_operand(
    argv: list[str],
    start: int,
    allowed: frozenset[str],
    takes_value: frozenset[str],
    state_noexec: bool = False,
    sticky_noexec: bool = False,
    plus_ends_options: bool = False,
) -> tuple[bool, str, bool, bool]:
    """``(found, script)`` for the first OPERAND at or after ``start``.

    WHY THIS EXISTS. ``_nested_script`` used to return ``argv[start]`` directly,
    which is the script only when nothing sits between. It frequently does:
    ``bash -c -- 'git push …'`` and ``bash -c -e 'git push …'`` both put an
    option-shaped token there, so the parser handed back ``--`` (or ``-e``) as
    the script and the real command was never parsed. MEASURED through the real
    hooks before the fix: exit 0 (ALLOW) from git_push_guard for a command it
    returns 2 for without the extra token.

    WHY ``found`` IS SEPARATE FROM THE STRING. An empty string is a VALID ``-c``
    command — ``bash -c '' -c 'git push …'`` runs nothing, exits 0, and the rest
    becomes ``$0``/``$1``. A truthiness test conflated that with "no operand
    here" and resumed scanning the positional arguments, reporting a nested
    ``git push`` for a command that never runs (Codex P2).

    ACCURACY, NOT GENEROSITY. An earlier version of this skipped every
    option-shaped token on the theory that over-skipping is the safe direction.
    It is not free: parsing a command the shell REFUSES makes a guard block
    something that was never going to run. So each bundle is validated against
    this interpreter's own ``allowed`` set, and an invocation the shell would
    reject resolves to no operand.

    The one place generosity is still right is the VALUE of ``-o``/``-O``. Its
    validity depends on a shell- and version-specific option-name table, and
    being wrong in the strict direction would hide a real command — a bypass —
    whereas being wrong in the permissive direction only over-blocks an
    invocation that fails anyway. So the value token is stepped over without
    being checked, deliberately.
    """
    j = start
    while j < len(argv):
        tok = argv[j]
        if tok == "+" and not plus_ends_options:
            # A LONE `+` IS AN EMPTY BUNDLE, NOT A TERMINATOR, after the
            # selector exactly as before it (#2218). The shell skips it and
            # keeps parsing options. MEASURED on bash 5.2 and dash: `-c + -n
            # CMD` runs NOTHING (the `-n` after `+` is an option, so no-exec is
            # on) and `-c + +n CMD` runs CMD. Treating `+` as a terminator
            # returned `+n` as the script and hid CMD from every guard: all
            # 872 bash and 792 dash misses in a 3-token sweep (80,160 shapes
            # per shell) had a lone `+` after the selector, and none remain
            # with this skip. `-c + CMD` still resolves to CMD either way.
            # zsh, ksh and mksh DO terminate here (`_LONE_PLUS_ENDS_OPTIONS`):
            # `zsh -c + +n CMD` runs `+n` and not CMD, so they take the
            # terminator branch below.
            j += 1
            continue
        if tok in ("-", "--", "+"):
            # END of option processing. The very next token IS the command
            # string even when it looks like an option: `bash -c -- '-x' CMD`
            # runs `-x` and makes CMD merely `$0`. Resuming the option scan here
            # reported CMD as the script and blocked a command that never ran.
            # A LONE `-` terminates the same way: MEASURED, `bash -c - cmd` runs
            # cmd (bash and dash).
            j += 1
            if j < len(argv):
                return (True, argv[j], state_noexec, sticky_noexec)
            return (False, "", state_noexec, sticky_noexec)
        # NOTE: `_nested_script`'s long-option skip is deliberately NOT mirrored
        # here, and the asymmetry is measured rather than an oversight. BEFORE
        # the selector, a long option is something bash processes on its way to
        # `-c`, so abandoning the argv hides a command that runs. AFTER it, the
        # long option can itself end the invocation — `bash -c --help CMD` and
        # `bash -c --dump-strings CMD` exit without running CMD — so resolving
        # PAST it and reporting the operand is a false block. Mirroring the skip
        # here produced exactly that: 13 new false blocks across the token-shape
        # sweep, every one in this position. Declining to resolve is correct.
        if tok[:1] in ("-", "+") and len(tok) > 1:
            # `+` bundles are option-DISABLES (`bash -c +e cmd` runs cmd);
            # `+o`/`+O` consume a value token exactly like `-o` (measured:
            # `bash -c +o foo cmd` never reaches cmd because foo is not a valid
            # option name — bash refuses the whole invocation). The letter set
            # is the same as for `-`: `set +x`/`set -x` are one option table.
            #
            # The no-exec checks used to apply to `-` bundles only, on the
            # rationale that `+` can never ENABLE no-exec. True of `n`, FALSE of
            # `D`: MEASURED, `bash -c +D CMD` and `bash +D -c CMD` both exit
            # without running CMD, because `D` selects dump mode as an
            # invocation ACTION rather than setting shell state (PR #2112).
            letters = tok[1:]
            letter_set = set(letters)
            if not letter_set - takes_value <= allowed:
                # the shell refuses this invocation
                return (False, "", state_noexec, sticky_noexec)
            n_values = sum(1 for ch in letters if ch in takes_value)
            if letter_set & _C_NO_EXEC_ACTION_LETTERS:
                sticky_noexec = True  # either sign, never cleared
            if letter_set & _C_NO_EXEC_STATE_LETTERS or any(
                v in _C_NO_EXEC_OPTION_VALUES
                for v in argv[j + 1 : j + 1 + n_values]
            ):
                # last occurrence wins: `-n` sets, `+n` clears
                state_noexec = tok[0] == "-"
            j += 1 + n_values
            continue
        return (True, tok, state_noexec, sticky_noexec)
    return (False, "", state_noexec, sticky_noexec)


# ── git-specific helpers ────────────────────────────────────────────────


def git_subcommand_index(
    argv: list[str], *, _options: list[tuple[str, str | None]] | None = None,
) -> int | None:
    """Index of the git subcommand token in ``argv``, or None.

    Exposed alongside :func:`git_subcommand` because a caller that needs the
    OPERANDS after the subcommand cannot recover this index on its own.
    ``argv.index(name)`` returns the FIRST token equal to the name, and a global
    option's operand may equal the subcommand's own name — ``git -C worktree worktree
    remove /tmp/x`` selects the ``-C`` operand, so the operand list starts one
    token early, the removal is not recognised, and the guard falls OPEN. Found
    by cross-model review, 2026-09-03.

    The alternative was for the caller to repeat the option-skipping loop below.
    That is replica drift: two copies of one rule, diverging silently the next
    time the option table grows. One scan, one source of truth.

    THIS WALK IS DELIBERATELY NOT CLOSED-WORLD, and the asymmetry with
    :func:`_verb_unresolved` is the load-bearing decision in this change.

    An earlier revision of it returned None for an option the module cannot
    classify — the honest answer to "which word is the verb". It was WRONG to
    ship, because None already means something else to every caller. Twenty-four
    call sites across five guards read "not the subcommand I gate" as "not my
    concern", so widening None widened the set of commands each guard ignores.
    MEASURED on that revision, against the same guards on merged main:
    ``git --bare worktree remove <path>`` went BLOCK -> allow in
    worktree_cwd_guard, and ``commit_skips_hooks`` flipped True -> False for a
    ``--no-verify`` behind any unclassified global — a fail-open introduced by a
    change whose entire purpose is to close one.

    So the inversion lives on :attr:`Segment.verb_unresolved`, which is a
    channel whose only meaning is "cannot tell" and which the callers that fail
    closed already consult. This function keeps main's best-effort answer: for
    an unlisted consumer it can still name the option's VALUE as the verb, which
    is the pre-existing residual, unchanged here and NOT closed by this change.
    Closing it means teaching each guard to consult the blind spot, which is
    per-guard work on five enforcement hooks and belongs in its own change.

    Read together: ask :func:`_verb_unresolved` whether the verb can be trusted;
    ask this for what it is. A caller that acts on the answer without asking the
    first question is exactly as exposed as it was before this change — no more,
    and for the push guard, which does ask, considerably less.
    """
    if not argv or _basename(argv[0]) != "git":
        return None
    i = 1
    while i < len(argv):
        t = argv[i]
        if t in _GIT_OPTS_WITH_ARG:
            if _options is not None:
                _options.append((t, argv[i + 1] if i + 1 < len(argv) else None))
            i += 2
            continue
        if t.startswith("-"):
            if _options is not None:
                if t.startswith(("-C", "-c")) and not t.startswith("--"):
                    _options.append((t[:2], t[2:] or None))
                else:
                    name, equals, value = t.partition("=")
                    _options.append((name, value if equals else None))
            i += 1
            continue
        return i
    return None


def git_subcommand(argv: list[str]) -> str | None:
    """The git subcommand for an argv whose executable is git, skipping git
    global options (including ``-c KEY=VAL`` / ``-C DIR`` which take a value)."""
    i = git_subcommand_index(argv)
    return None if i is None else argv[i]


class PushArgKind(enum.Enum):
    GLOBAL = "global"
    GLOBAL_VALUE = "global_value"
    LONG = "long"
    LONG_VALUE = "long_value"
    SHORT = "short"
    SHORT_VALUE = "short_value"
    PLUS = "plus"
    POSITIONAL = "positional"


class PushArg(NamedTuple):
    kind: PushArgKind
    text: str


# Measured from `git push -h` on git 2.34.1, 2.43.0, and 2.55.0.
# `branches` and `verify` are listed only from 2.43.0; 2.34.1 accepts
# `--verify` as the negation of `--no-verify` without listing it, and has no
# `--branches`.
GIT_PUSH_LONG_OPTIONS: dict[str, str] = {
    "all": "none",
    "atomic": "none",
    "branches": "none",
    "delete": "none",
    "dry-run": "none",
    "exec": "value",
    "follow-tags": "none",
    "force": "none",
    "force-if-includes": "none",
    "force-with-lease": "optional",
    "ipv4": "none",
    "ipv6": "none",
    "mirror": "none",
    "no-verify": "none",
    "porcelain": "none",
    "prune": "none",
    "progress": "none",
    "push-option": "value",
    "receive-pack": "value",
    "recurse-submodules": "value",
    "repo": "value",
    "set-upstream": "none",
    "signed": "optional",
    "tags": "none",
    "thin": "none",
    "quiet": "none",
    "verbose": "none",
    "verify": "none",
}
GIT_PUSH_SHORT_VALUE_LETTERS = frozenset("o")
_GIT_PUSH_LONG_OPTION_CANDIDATES = frozenset(GIT_PUSH_LONG_OPTIONS) | frozenset(
    f"no-{option}" for option in GIT_PUSH_LONG_OPTIONS
)


def _canonical_push_long_option(name: str) -> str:
    if name in _GIT_PUSH_LONG_OPTION_CANDIDATES:
        return name
    matches = {
        candidate
        for candidate in _GIT_PUSH_LONG_OPTION_CANDIDATES
        if candidate.startswith(name)
    }
    return next(iter(matches)) if len(matches) == 1 else name


def push_arg_stream(argv: list[str]) -> list[PushArg] | None:
    """Classify a ``git push`` argv with git's measured option grammar.

    Returns ``None`` when ``argv`` is not a git push and ``[]`` for bare
    ``git push``. Unique long-option prefixes are canonicalised as git does;
    ambiguous and unknown options stay raw because git rejects those commands.
    The option arities were measured from ``git push -h`` on git 2.34.1,
    2.43.0, and 2.55.0 and are checked against the installed CLI by
    ``test_git_push_option_table.py``. Git 2.34.1 accepts ``--verify`` as the
    negation of ``--no-verify`` without listing it, and has no ``--branches``;
    both are listed from 2.43.0.
    """
    push_index = git_subcommand_index(argv)
    if push_index is None or argv[push_index] != "push":
        return None

    out: list[PushArg] = []
    i = 1
    while i < push_index:
        arg_text = argv[i]
        if arg_text in _GIT_OPTS_WITH_ARG:
            out.append(PushArg(PushArgKind.GLOBAL_VALUE, arg_text))
            i += 2
        elif arg_text.startswith("-"):
            out.append(PushArg(PushArgKind.GLOBAL, arg_text))
            i += 1
        else:
            return None

    i = push_index + 1
    end_options = False
    while i < len(argv):
        arg_text = argv[i]
        if arg_text == "--" and not end_options:
            end_options = True
            i += 1
            continue
        if end_options:
            kind = PushArgKind.PLUS if arg_text.startswith("+") else PushArgKind.POSITIONAL
            out.append(PushArg(kind, arg_text))
            i += 1
            continue
        if arg_text.startswith("--"):
            raw_name, equals, value = arg_text[2:].partition("=")
            name = _canonical_push_long_option(raw_name)
            suffix = f"={value}" if equals else ""
            out.append(PushArg(PushArgKind.LONG, f"--{name}{suffix}"))
            i += 1
            arity_name = name[3:] if name.startswith("no-") else name
            if (
                not equals
                and not name.startswith("no-")
                and GIT_PUSH_LONG_OPTIONS.get(arity_name) == "value"
                and i < len(argv)
            ):
                out.append(PushArg(PushArgKind.LONG_VALUE, argv[i]))
                i += 1
            continue
        if arg_text.startswith("+"):
            out.append(PushArg(PushArgKind.PLUS, arg_text))
            i += 1
            continue
        if arg_text.startswith("-") and len(arg_text) > 1:
            i += 1
            letters = arg_text[1:]
            for position, letter in enumerate(letters):
                out.append(PushArg(PushArgKind.SHORT, letter))
                if letter in GIT_PUSH_SHORT_VALUE_LETTERS:
                    glued = letters[position + 1 :]
                    if glued:
                        out.append(PushArg(PushArgKind.SHORT_VALUE, glued))
                    elif i < len(argv):
                        out.append(PushArg(PushArgKind.SHORT_VALUE, argv[i]))
                        i += 1
                    break
            continue
        out.append(PushArg(PushArgKind.POSITIONAL, arg_text))
        i += 1
    return out


#: Per-(group, subcommand) flag model for gh, MEASURED by parsing
#: ``gh help <group> <sub>`` on gh 2.78.0 — a flag takes a value iff its help
#: line carries a placeholder (``string``, ``int``, ``[HOST/]OWNER/REPO``, …).
#: Each row is ``(value_flags, valueless_flags)``.
#:
#: The per-subcommand split is load-bearing, not a preference: the same short
#: flag means different things under different commands — MEASURED, ``gh api
#: -f`` is ``--raw-field`` (a value) while ``gh pr create -f`` is ``--fill``
#: (none). A single flat table is not a correct model of this CLI, which is
#: why three argv walks each re-derived it wrong (#2209). The drift test in
#: ``tests/test_hooks/test_gh_flag_table.py`` re-reads ``gh help`` and fails
#: when a release moves an arity, so the table is checked rather than trusted.
_GH_FLAG_TABLE: dict[tuple[str, str], tuple[frozenset[str], frozenset[str]]] = {
    ("api", ""): (frozenset({'--cache', '--field', '--header', '--hostname', '--input', '--jq', '--method', '--preview', '--raw-field', '--template', '-F', '-H', '-X', '-f', '-p', '-q', '-t'}),
        frozenset({'--allow-escape-sequences', '--help', '--include', '--paginate', '--silent', '--slurp', '--verbose', '-i'})),
    ("cache", "list"): (frozenset({'--jq', '--json', '--key', '--limit', '--order', '--ref', '--repo', '--sort', '--template', '-L', '-O', '-R', '-S', '-k', '-q', '-r', '-t'}),
        frozenset({'--help'})),
    ("gist", "list"): (frozenset({'--filter', '--limit', '-L'}),
        frozenset({'--help', '--include-content', '--public', '--secret'})),
    ("issue", "close"): (frozenset({'--comment', '--duplicate-of', '--reason', '--repo', '-R', '-c', '-r'}),
        frozenset({'--help'})),
    ("issue", "comment"): (frozenset({'--attach', '--body', '--body-file', '--repo', '-F', '-R', '-b'}),
        frozenset({'--create-if-none', '--delete-last', '--edit-last', '--editor', '--help', '--web', '--yes', '-e', '-w'})),
    ("issue", "create"): (frozenset({'--assignee', '--attach', '--blocked-by', '--blocking', '--body', '--body-file', '--label', '--milestone', '--project', '--parent', '--recover', '--repo', '--template', '--title', '--type', '-F', '-R', '-T', '-a', '-b', '-l', '-m', '-p', '-t'}),
        frozenset({'--editor', '--help', '--web', '-e', '-w'})),
    ("issue", "edit"): (frozenset({'--add-assignee', '--add-blocked-by', '--add-blocking', '--add-label', '--add-project', '--add-sub-issue', '--attach', '--body', '--body-file', '--milestone', '--parent', '--remove-assignee', '--remove-blocked-by', '--remove-blocking', '--remove-label', '--remove-project', '--remove-sub-issue', '--repo', '--title', '--type', '-F', '-R', '-b', '-m', '-t'}),
        frozenset({'--help', '--remove-milestone'})),
    ("issue", "list"): (frozenset({'--app', '--assignee', '--author', '--jq', '--json', '--label', '--limit', '--mention', '--milestone', '--repo', '--search', '--state', '--template', '--type', '-A', '-L', '-R', '-S', '-a', '-l', '-m', '-q', '-s', '-t'}),
        frozenset({'--help', '--web', '-w'})),
    ("issue", "view"): (frozenset({'--jq', '--json', '--repo', '--template', '-R', '-q', '-t'}),
        frozenset({'--comments', '--help', '--web', '-c', '-w'})),
    ("label", "list"): (frozenset({'--jq', '--json', '--limit', '--order', '--repo', '--search', '--sort', '--template', '-L', '-R', '-S', '-q', '-t'}),
        frozenset({'--help', '--web', '-w'})),
    ("pr", "checks"): (frozenset({'--interval', '--jq', '--json', '--repo', '--template', '-R', '-i', '-q', '-t'}),
        frozenset({'--fail-fast', '--help', '--required', '--watch', '--web', '-w'})),
    ("pr", "close"): (frozenset({'--comment', '--repo', '-R', '-c'}),
        frozenset({'--delete-branch', '--help', '-d'})),
    ("pr", "comment"): (frozenset({'--attach', '--body', '--body-file', '--repo', '-F', '-R', '-b'}),
        frozenset({'--create-if-none', '--delete-last', '--edit-last', '--editor', '--help', '--web', '--yes', '-e', '-w'})),
    ("pr", "create"): (frozenset({'--assignee', '--attach', '--base', '--body', '--body-file', '--head', '--label', '--milestone', '--project', '--recover', '--repo', '--reviewer', '--template', '--title', '-B', '-F', '-H', '-R', '-T', '-a', '-b', '-l', '-m', '-p', '-r', '-t'}),
        frozenset({'--draft', '--dry-run', '--editor', '--fill', '--fill-first', '--fill-verbose', '--help', '--no-maintainer-edit', '--web', '-d', '-e', '-f', '-w'})),
    ("pr", "diff"): (frozenset({'--color', '--exclude', '--repo', '-R', '-e'}),
        frozenset({'--help', '--name-only', '--patch', '--web', '-w'})),
    ("pr", "edit"): (frozenset({'--add-assignee', '--add-label', '--add-project', '--add-reviewer', '--attach', '--base', '--body', '--body-file', '--milestone', '--remove-assignee', '--remove-label', '--remove-project', '--remove-reviewer', '--repo', '--title', '-B', '-F', '-R', '-b', '-m', '-t'}),
        frozenset({'--help', '--remove-milestone'})),
    ("pr", "list"): (frozenset({'--app', '--assignee', '--author', '--base', '--head', '--jq', '--json', '--label', '--limit', '--repo', '--search', '--state', '--template', '-A', '-B', '-H', '-L', '-R', '-S', '-a', '-l', '-q', '-s', '-t'}),
        frozenset({'--draft', '--help', '--web', '-d', '-w'})),
    ("pr", "merge"): (frozenset({'--author-email', '--body', '--body-file', '--match-head-commit', '--repo', '--subject', '-A', '-F', '-R', '-b', '-t'}),
        frozenset({'--admin', '--auto', '--delete-branch', '--disable-auto', '--help', '--merge', '--rebase', '--squash', '-d', '-m', '-r', '-s'})),
    ("pr", "ready"): (frozenset({'--repo', '-R'}),
        frozenset({'--help', '--undo'})),
    ("pr", "view"): (frozenset({'--jq', '--json', '--repo', '--template', '-R', '-q', '-t'}),
        frozenset({'--comments', '--help', '--web', '-c', '-w'})),
    ("release", "list"): (frozenset({'--jq', '--json', '--limit', '--order', '--repo', '--template', '-L', '-O', '-R', '-q', '-t'}),
        frozenset({'--exclude-drafts', '--exclude-pre-releases', '--help'})),
    ("repo", "list"): (frozenset({'--jq', '--json', '--language', '--limit', '--template', '--topic', '--visibility', '-L', '-l', '-q', '-t'}),
        frozenset({'--archived', '--fork', '--help', '--no-archived', '--source'})),
    ("repo", "view"): (frozenset({'--branch', '--jq', '--json', '--template', '-b', '-q', '-t'}),
        frozenset({'--help', '--web', '-w'})),
    ("run", "list"): (frozenset({'--branch', '--commit', '--created', '--event', '--jq', '--json', '--limit', '--repo', '--status', '--template', '--user', '--workflow', '-L', '-R', '-b', '-c', '-e', '-q', '-s', '-t', '-u', '-w'}),
        frozenset({'--all', '--help', '-a'})),
    ("run", "view"): (frozenset({'--attempt', '--job', '--jq', '--json', '--repo', '--template', '-R', '-a', '-j', '-q', '-t'}),
        frozenset({'--exit-status', '--help', '--log', '--log-failed', '--verbose', '--web', '-v', '-w'})),
    ("search", "code"): (frozenset({'--extension', '--filename', '--jq', '--json', '--language', '--limit', '--match', '--owner', '--repo', '--size', '--template', '-L', '-R', '-q', '-t'}),
        frozenset({'--help', '--web', '-w'})),
    ("search", "commits"): (frozenset({'--author', '--author-date', '--author-email', '--author-name', '--committer', '--committer-date', '--committer-email', '--committer-name', '--hash', '--jq', '--json', '--limit', '--order', '--owner', '--parent', '--repo', '--sort', '--template', '--tree', '--visibility', '-L', '-R', '-q', '-t'}),
        frozenset({'--help', '--merge', '--web', '-w'})),
    ("search", "issues"): (frozenset({'--app', '--assignee', '--author', '--closed', '--commenter', '--comments', '--created', '--interactions', '--involves', '--jq', '--json', '--label', '--language', '--limit', '--match', '--mentions', '--milestone', '--order', '--owner', '--project', '--reactions', '--repo', '--search-type', '--sort', '--state', '--team-mentions', '--template', '--updated', '--visibility', '-L', '-R', '-q', '-t'}),
        frozenset({'--archived', '--help', '--include-prs', '--locked', '--no-assignee', '--no-label', '--no-milestone', '--no-project', '--web', '-w'})),
    ("search", "prs"): (frozenset({'--app', '--assignee', '--author', '--base', '--checks', '--closed', '--commenter', '--comments', '--created', '--head', '--interactions', '--involves', '--jq', '--json', '--label', '--language', '--limit', '--match', '--mentions', '--merged-at', '--milestone', '--order', '--owner', '--project', '--reactions', '--repo', '--review', '--review-requested', '--reviewed-by', '--sort', '--state', '--team-mentions', '--template', '--updated', '--visibility', '-B', '-H', '-L', '-R', '-q', '-t'}),
        frozenset({'--archived', '--draft', '--help', '--locked', '--merged', '--no-assignee', '--no-label', '--no-milestone', '--no-project', '--web', '-w'})),
    ("search", "repos"): (frozenset({'--created', '--followers', '--forks', '--good-first-issues', '--help-wanted-issues', '--include-forks', '--jq', '--json', '--language', '--license', '--limit', '--match', '--number-topics', '--order', '--owner', '--size', '--sort', '--stars', '--template', '--topic', '--updated', '--visibility', '-L', '-q', '-t'}),
        frozenset({'--archived', '--help', '--web', '-w'})),
    ("workflow", "list"): (frozenset({'--jq', '--json', '--limit', '--repo', '--template', '-L', '-R', '-q', '-t'}),
        frozenset({'--all', '--help', '-a'})),
}

#: ``gh issue new`` is an alias of ``gh issue create`` (``gh help issue new`` prints
#: the create help), so it shares the row rather than falling back to the union.
_GH_FLAG_TABLE[("issue", "new")] = _GH_FLAG_TABLE[("issue", "create")]

#: The subcommands that file a new issue, and the tokens that make one open the
#: browser instead (pflag's true spellings of ``--web``). Shared by the hooks that
#: read an issue create, so they agree on what files one.
GH_ISSUE_CREATE_SUBCOMMANDS = frozenset({"create", "new"})
#: pflag's boolean value set (``strconv.ParseBool``): gh rejects any other value.
GH_TRUE_VALUES = frozenset({"1", "t", "T", "TRUE", "true", "True"})
GH_FALSE_VALUES = frozenset({"0", "f", "F", "FALSE", "false", "False"})
GH_WEB_FLAGS = frozenset({"--web", "-w"}) | frozenset(
    f"{flag}={value}" for flag in ("--web", "-w") for value in GH_TRUE_VALUES
)


def gh_bool(opts: list[tuple[str, str | None]], names: frozenset[str]) -> bool | None:
    """The value gh gives a boolean option, from :func:`gh_option_values` pairs.

    The last spelling wins, as in pflag; a bare flag is true; absent is false. None
    when any value is outside pflag's boolean set (``--web=yes``, ``--web=``): gh
    refuses the command, so a caller must not read it as false."""
    state = False
    for name, value in opts:
        if name not in names:
            continue
        if value is None or value in GH_TRUE_VALUES:
            state = True
        elif value in GH_FALSE_VALUES:
            state = False
        else:
            return None
    return state


#: The UNION across every modeled row, used while the command path is still
#: unresolved — which is exactly where gh itself applies it. MEASURED against
#: the real CLI: ``gh -X PATCH api --help`` resolves to ``gh api`` and
#: ``gh -c note pr close --help`` resolves to ``gh pr close``, so a
#: subcommand-local value flag consumes its argument BEFORE the group; and
#: ``gh -f pr create --help`` FAILS with ``unknown command "create"`` because
#: ``-f`` — a value flag under ``api`` — ate ``pr``. Union semantics before the
#: path resolves is therefore not an approximation of gh's behaviour, it IS
#: the behaviour. After the path resolves the walk switches to that row's own
#: table, where ``-f`` under ``gh pr create`` is correctly valueless.
_GH_ALL_VALUE_FLAGS = frozenset().union(*(v for v, _ in _GH_FLAG_TABLE.values()))
_GH_ALL_BOOL_FLAGS = frozenset().union(*(b for _, b in _GH_FLAG_TABLE.values()))

#: Groups that CONTAIN subcommands (the second bare word is a verb) versus
#: leaf commands like ``api``, whose next bare word is an operand.
_GH_GROUPS = frozenset({g for g, s in _GH_FLAG_TABLE if s})

#: Root-level flags gh accepts before any command.
_GH_ROOT_FLAGS = frozenset({"--help", "--version", "-h", "-v"})


def _gh_option(tok: str, value_flags: frozenset[str]) -> tuple[str, str | None]:
    """Split a gh option token into (name, glued-value-or-None).

    Three spellings of one option answer the same: ``--repo o/r``,
    ``--repo=o/r``, ``-Ro/r``. The glued short form is recognised only when the
    short is a KNOWN value flag in the active set — a boolean short bundled
    with others must not absorb the remainder as a value.
    """
    if tok.startswith("--"):
        name, sep, val = tok.partition("=")
        return name, (val if sep else None)
    if tok.startswith("-") and len(tok) > 2:
        head = tok[:2]
        if head in value_flags:
            rest = tok[2:]
            if rest.startswith("="):
                # ``-b=`` is pflag's attached EMPTY value — stripping the '='
                # to "" and reporting None would consume the NEXT token as
                # the value, hiding a verb like `create` behind it.
                return head, rest[1:]
            return head, rest or None
    return tok, None


class GhInvocation(NamedTuple):
    """A gh argv resolved to its command path, operands, and the dashed tokens
    no modeled flag row could classify. ``path_end`` is the argv index just
    past the last command-path token: the boundary where a caller switches
    from the union flag table to the resolved row's own.
    """

    group: str
    subcommand: str | None
    positionals: tuple[str, ...]
    unmodelled: tuple[str, ...]
    path_end: int


def gh_command(argv: list[str]) -> GhInvocation | None:
    """Resolve a ``gh`` argv to its (group, subcommand, positionals), or None.

    The single argv walk every consumer uses — the fix for the same defect
    arriving three times in three different argv walkers (#2209). Before the
    command path resolves it applies the union of all modeled value flags,
    matching gh's own traversal (see :data:`_GH_ALL_VALUE_FLAGS`); after it
    resolves it applies that row's own table.

    ``unmodelled`` reports rather than decides: a dashed token in no modeled
    row is returned to the CALLER, because the right fail direction differs —
    a fail-closed gate wants to assume it takes a value (conservative), a
    fail-open advisory the opposite. gh's own parser is closed-world, so an
    unmodelled flag most likely means the command exits 1 — but that is gh's
    claim, and a flag added by a newer release would make it wrong.

    ``path_end`` lets a caller that scans argv for option VALUES (fields,
    methods) apply the same two-phase grammar this walk does — the union
    before the path, the resolved row after — rather than one flat set for
    the whole argv. The flat set is wrong post-path: ``-i`` takes a value
    under ``pr checks`` but none under ``api``, so a union-only scan reads
    ``gh api … -i -X PATCH`` as ``-i`` consuming ``-X`` (the ``-i`` name is
    in the union), hiding the PATCH. If the path never resolved (``path_end``
    is 0), the union applies to the whole argv — matching gh, which eats the
    "group" word as a flag value in exactly that case.
    """
    if not argv or _basename(argv[0]) != "gh":
        return None
    path: list[str] = []
    positionals: list[str] = []
    unmodelled: list[str] = []
    value_flags = _GH_ALL_VALUE_FLAGS
    bool_flags = _GH_ALL_BOOL_FLAGS | _GH_ROOT_FLAGS
    capacity = 1  # until the group word says otherwise
    path_end = 0  # argv index just past the last command-path token
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            positionals.extend(argv[i + 1 :])
            break
        if tok.startswith("-") and tok != "-":
            name, glued = _gh_option(tok, value_flags)
            if name in value_flags:
                i += 1 if glued is not None else 2
                continue
            if name in bool_flags or tok in bool_flags:
                i += 1
                continue
            unmodelled.append(tok)
            i += 1
            continue
        if len(path) < capacity:
            path.append(tok)
            if len(path) == 1 and path[0] in _GH_GROUPS:
                capacity = 2
            if len(path) == capacity:
                path_end = i + 1
                row = _GH_FLAG_TABLE.get((path[0], path[1] if capacity == 2 else ""))
                if row is not None:
                    value_flags, bool_flags = row[0], row[1] | _GH_ROOT_FLAGS
        else:
            positionals.append(tok)
        i += 1
    if not path:
        return None
    return GhInvocation(
        path[0],
        path[1] if len(path) > 1 else None,
        tuple(positionals),
        tuple(unmodelled),
        path_end,
    )


def gh_pr_subcommand(argv: list[str]) -> str | None:
    """For a ``gh`` argv, the subcommand after ``pr`` (create/merge/…), else None.

    Scans for the ``pr`` token so a global flag before it
    (``gh --repo o/r pr merge``) does not evade detection. A value-taking flag
    BETWEEN ``pr`` and the subcommand (``gh pr -R o/r merge``) is consumed WITH
    its value — the value must never be mistaken for the subcommand, or every
    downstream gate (merge/create/comment) silently skips that segment: the
    separated ``-R o/r`` form let ``gh pr -R o/r merge N --admin`` bypass ALL
    fail-closed merge gates (found 2026-08-13 via the escalation-gate review).

    The walk uses the union flag table in BOTH positions — deliberately
    broader than real gh, which resolves a command path and then applies
    only that row's flags (measured 2026-09: union semantics hold before
    the command path; between group and verb a colliding flag is rejected,
    it does not consume the next word). The old spec consumed only
    ``-R/--repo``, so a subcommand-local value flag between the group and
    its verb put its own VALUE in the verb slot — ``gh pr -c note close 1``
    read ``note`` as the subcommand (a real close reported as no close), and
    ``gh -X PATCH api`` put ``PATCH`` in the group slot. Over-consumption
    here is the safe direction — real gh errors on ``gh pr -c note close 1``,
    reading it as a close can only over-match the fail-closed gate. Unknown
    dashed tokens are NOT consumed — in this fail-closed direction a skipped
    word is the dangerous miss, not a false match.
    """
    if not argv or _basename(argv[0]) != "gh":
        return None
    i = 1
    while i < len(argv):
        t = argv[i]
        name, glued = _gh_option(t, _GH_ALL_VALUE_FLAGS)
        if name in _GH_ALL_VALUE_FLAGS:
            i += 1 if glued is not None else 2
            continue
        if t.startswith("-") and t != "-":
            i += 1
            continue
        if t == "pr":
            j = i + 1
            while j < len(argv):
                u = argv[j]
                uname, uglued = _gh_option(u, _GH_ALL_VALUE_FLAGS)
                if uname in _GH_ALL_VALUE_FLAGS:
                    j += 1 if uglued is not None else 2
                    continue
                if u.startswith("-") and u != "-":
                    j += 1
                    continue
                return u
            return None
        i += 1
    return None


#: ``gh api`` options that add a request parameter. MEASURED from ``gh api
#: --help`` (gh 2.101.0): any of them switches the default method from GET to
#: POST, and ``-F key=@file`` reads the value from a file.
_GH_API_FIELD_FLAGS = frozenset({"-f", "--raw-field", "-F", "--field"})


class GhApiRequest(NamedTuple):
    """A ``gh api`` invocation as gh will send it, read from argv alone.

    ``method`` is the effective HTTP method, upper-cased: the ``-X``/``--method``
    value when given (the LAST one, as gh keeps it), otherwise POST when any
    parameter or ``--input`` body is supplied, otherwise GET — gh's own
    documented defaulting. ``fields`` are the ``(key, value)`` pairs of every
    parameter flag; ``has_input`` is a ``--input`` body (a file or stdin, whose
    content argv cannot show). ``unmodelled`` are dashed tokens no modeled flag
    row classifies, returned for the CALLER to choose a fail direction, as
    :func:`gh_command` does.
    """

    endpoint: str | None
    method: str
    fields: tuple[tuple[str, str], ...]
    has_input: bool
    unmodelled: tuple[str, ...]


def gh_api_request(argv: list[str]) -> GhApiRequest | None:
    """Structured read of a ``gh api`` argv, or None when ``api`` is not the group.

    Options are read on BOTH sides of the group word, as gh accepts them there
    (``gh -X PATCH api …`` resolves), with the same two-phase flag table
    :func:`gh_command` uses: the union before the command path, the ``api`` row
    after it, so a value is never mistaken for a flag (``gh api … -i -X PATCH``
    keeps its PATCH). The endpoint is the first positional after the path."""
    inv = gh_command(argv)
    if inv is None or inv.group != "api":
        return None
    api_values = _GH_FLAG_TABLE[("api", "")][0]
    fields: list[tuple[str, str]] = []
    method: str | None = None
    has_input = False
    positional_only = False
    i = 1
    while i < len(argv):
        tok = argv[i]
        if positional_only or not tok.startswith("-") or tok == "-":
            i += 1
            continue
        if tok == "--":
            positional_only = True
            i += 1
            continue
        flags = _GH_ALL_VALUE_FLAGS if i < inv.path_end else api_values
        name, value = _gh_option(tok, flags)
        if value is None and name in flags:
            i += 1
            value = argv[i] if i < len(argv) else ""
        if value is not None:
            if name in _GH_API_FIELD_FLAGS:
                key, _sep, val = value.partition("=")
                fields.append((key, val))
            elif name in ("-X", "--method"):
                method = value
            elif name == "--input":
                has_input = True
        i += 1
    if method is None:
        method = "POST" if fields or has_input else "GET"
    return GhApiRequest(
        inv.positionals[0] if inv.positionals else None,
        method.upper(),
        tuple(fields),
        has_input,
        inv.unmodelled,
    )


def gh_option_values(argv: list[str], names: frozenset[str]) -> list[tuple[str, str | None]]:
    """Every option in ``names`` that a ``gh`` argv carries, in argv order.

    Each is ``(name, value)``: a value flag's argument (glued, ``=``-attached or the
    next token, the last of which may start with a dash: ``-b --help`` is a body),
    or a boolean's ``=``-attached value, or None for a bare boolean. Names are
    matched as spelled (``-R`` and ``--repo`` are separate entries). The walk is
    :func:`gh_api_request`'s two-phase grammar: the union of every row before the
    command path, the resolved row after it. Returns [] for a non-``gh`` argv.
    """
    inv = gh_command(argv)
    if inv is None:
        return []
    row = _GH_FLAG_TABLE.get((inv.group, inv.subcommand or ""))
    post_values = row[0] if row is not None else _GH_ALL_VALUE_FLAGS
    out: list[tuple[str, str | None]] = []
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            break
        if not tok.startswith("-") or tok == "-":
            i += 1
            continue
        flags = _GH_ALL_VALUE_FLAGS if i < inv.path_end else post_values
        name, value = _gh_option(tok, flags)
        if name in flags and value is None:
            i += 1
            value = argv[i] if i < len(argv) else ""
        if name in names:
            out.append((name, value))
        i += 1
    return out


_GH_HELP_FLAGS = frozenset({"-h", "--help"})


def gh_requests_help(argv: list[str]) -> bool:
    """Whether a ``gh`` argv only prints help: ``-h``/``--help`` present as a FLAG.

    A flag's VALUE is not a flag: ``gh pr comment 5 --body --help`` posts the
    text ``--help`` (a string flag takes the next argument even when it starts
    with a dash). So each value flag's argument is skipped, with the same
    two-phase table :func:`gh_command` uses — the union before the command path,
    the resolved row after it.

    A flag no table knows could take a value too (MEASURED, gh 2.101:
    ``gh variable get FOO --env --help`` RAN, with ``--help`` as the env name),
    so help counts only when every dashed token before it is a KNOWN flag: one
    of the resolved row's, or, before the path, ``-R``/``--repo``. A command
    whose row is not modelled therefore counts as help only when nothing dashed
    comes before the help flag. Any doubt reads as "runs"."""
    inv = gh_command(argv)
    if inv is None:
        return False
    row = _GH_FLAG_TABLE.get((inv.group, inv.subcommand or ""))
    post_values = row[0] if row is not None else frozenset()
    post_known = (row[0] | row[1]) if row is not None else frozenset()
    pre_values = frozenset({"-R", "--repo"})
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return False
        if not tok.startswith("-") or tok == "-":
            i += 1
            continue
        pre = i < inv.path_end
        values = pre_values if pre else post_values
        name, glued = _gh_option(tok, values)
        if name in _GH_HELP_FLAGS and glued is None:
            return True
        if name in values:
            i += 1 if glued is not None else 2
            continue
        if not pre and name in post_known:
            i += 1
            continue
        return False  # an unknown flag: it may have taken the next word
    return False


def commit_skips_hooks(argv: list[str]) -> bool:
    """Whether a ``git commit`` argv carries --no-verify / -n (bundled or not).

    Parses real argv tokens, so a quoted ``'--no-verify'`` counts and an
    attached message ``-minitial`` does NOT (that is ``-m initial``).
    """
    i = git_subcommand_index(argv)
    if i is None or argv[i] != "commit":
        return False
    i += 1  # move past "commit"
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            break  # everything after -- is a pathspec, not a flag
        if tok == "--no-verify":
            return True
        if tok.startswith("--"):
            i += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            consumes_next = False
            j = 1
            while j < len(tok):
                ch = tok[j]
                if ch == "n":
                    return True
                if ch in _COMMIT_ARG_FLAGS:
                    # a message/file flag: its value is the rest of this token,
                    # or — if it is the last char — the NEXT token (skip it, so a
                    # message beginning with "-n…" is not re-scanned as a flag).
                    consumes_next = j == len(tok) - 1
                    break
                j += 1
            i += 2 if consumes_next else 1
            continue
        break  # a bare positional (pathspec) — no more flags
    return False


def executes(command: str, exe: str, subcommand: str | None = None) -> list[Segment]:
    """All segments running ``exe`` (optionally with a given git subcommand)."""
    hits = []
    for seg in analyze(command):
        if seg.exe != exe:
            continue
        if subcommand is not None and git_subcommand(seg.argv) != subcommand:
            continue
        hits.append(seg)
    return hits
