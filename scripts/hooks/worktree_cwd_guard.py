#!/usr/bin/env python3
"""PreToolUse hook: worktree safety guard (removal protection + relocation block).

Three modes:
  1. Bash matcher (default) — intercepts `git worktree remove` commands.
  2. ExitWorktree matcher (--exit-worktree) — intercepts ExitWorktree tool
     with action "remove".
  3. EnterWorktree matcher (--enter-worktree) — hard-blocks the EnterWorktree
     tool, which would RELOCATE the session into a worktree and make the
     conversation unfindable via /resume (see _handle_enter_worktree).

A Bash command that names a path inside a worktree the reaper has already
archived is allowed, with an advisory (`additionalContext`, never a block)
saying when and why it was archived and the exact `--recover` command (#2406).
The advisory is computed only on paths that allow the command, and any failure
to compute or emit it leaves the verdict untouched.

Removal modes (1 + 2):
  - If another process has its CWD inside the target worktree → hard block
    with PID list (cross-session safety).
  - If the current session's CWD IS the target → hard block (self-brick
    prevention).
  - If no conflicts → still block. Worktrees are never removed directly.
    The lifecycle manager (scripts/worktree_lifecycle.py) handles cleanup
    via a trash bin with 7-day recovery.

Incident 1: 2026-05-27 — Session bricked after deleting its own worktree.
Incident 2: 2026-06-09 — Session B deleted worktree still used by Session A,
turning A into a zombie.
Incident 3: 2026-06-29 — EnterWorktree silently relocated a multi-day session
into the `morning-report-nextsteps` worktree; its transcript moved to a
separate Claude Code project slug, so /resume from the main repo no longer
listed it (11 such `wt-*` relocation stubs had accumulated).

Stdlib-only. A malformed hook payload fails open. A command that mentions a
removal but cannot be read is refused, and so is one that runs a removal under
`xargs` or `parallel` without naming the worktree or the operation, or hands the
removal to a shell or `source` through stdin.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import sys

# Self-locate so hook_input resolves whether run as a script or imported (tests).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from hook_input import (  # noqa: E402
        degraded_exit,
        read_payload,
        run_guard,
        tool_input,
    )
except Exception:  # noqa: BLE001 — a missing NEW helper must block.
    if __name__ != "__main__":
        raise
    # REVERSE version skew: this guard may be newer than hook_input.py, in which case
    # nothing it could import can recover it — degraded_exit is the thing that is
    # missing. So fail closed locally. The exception is not rendered (even __str__ can
    # raise) and os._exit is used so a broken diagnostic stream cannot replace exit 2
    # during interpreter shutdown.
    try:
        sys.stderr.write(
            "GUARD DEGRADED (worktree_cwd_guard): shared hook_input is incompatible; "
            "BLOCKING until the hook tree is repaired.\n"
        )
        sys.stderr.flush()
    except BaseException:  # noqa: BLE001 — diagnostics cannot change fail direction.
        pass
    os._exit(2)

# DEGRADED-path mention set, defined ABOVE the guarded import so it survives that
# import failing. `run_guard`'s own docstring names worktree removal among the
# operations for which fail-closed is correct, and this guard exited 1 on a poisoned
# tree until now — so the helper listed a guard it did not cover.
#
# ONE TOKEN, and a distinctive one: MEASURED over 74,282 real commands it appears in
# 2,245 (3.02%). That is the price of the broken-tree state and it is small, which is
# what makes wiring this guard right where wiring the background-pipe guard would be
# wrong (its only usable token is the pipe character, at 70.30%).
_DEGRADED_GATED = r"\bworktree\b"

try:
    from shell_parse import (  # noqa: E402
        analyze_checked,
        git_subcommand_index,
        mention_views,
        mentions,
        untokenizable,
    )
except Exception as _exc:  # noqa: BLE001 — exit 1 is NON-blocking; see degraded_exit.
    if __name__ != "__main__":
        raise
    degraded_exit("worktree_cwd_guard", gated=_DEGRADED_GATED, exc=_exc)

try:  # noqa: E402
    import discarded_write
except Exception:  # noqa: BLE001 — GUARDED: an unguarded import failure would abort
    # module load → exit 1 → CC reads non-2 as NON-blocking → the removal RUNS.
    discarded_write = None  # type: ignore[assignment]

# The archived-worktree advisory (#2406) and its bounded writer, both OPTIONAL
# for the same reason as `discarded_write` above: an unguarded import failure
# here would abort module load and fail the removal guard OPEN. Without them
# the guard simply allows without the advisory; every removal verdict is
# unchanged.
try:  # noqa: E402
    import worktree_archive_notice
except Exception:  # noqa: BLE001 — advisory unavailable, guard unaffected.
    worktree_archive_notice = None  # type: ignore[assignment]

try:  # noqa: E402
    import hook_output
except Exception:  # noqa: BLE001 — advisory unavailable, guard unaffected.
    hook_output = None  # type: ignore[assignment]

# Kept ONLY for the untokenizable fallback below and as a cheap pre-gate — never
# as the verdict. As the verdict it was quote-blind: it matched the phrase inside
# a quoted grep pattern, a heredoc body or a commit message, and target
# extraction then read the following word as a path, so a read-only search was
# refused with "use the lifecycle manager". Observed over 51,052 (command,
# directory) pairs, replayed from the directory each was typed in: this coarse
# predicate blocks 154, the parser below also blocks 154, and 148 are common —
# so the swap releases 6 mentions and catches 6 real removals.
#
# PROVENANCE, because the distinction matters: this is one operator's local
# session history at 2026-09-03, not a published result. The corpus is built
# from real transcripts and holds secrets passed in argv, so it can never be
# checked in and no reader or fork can reproduce or falsify these totals. Treat
# them as the SCALE at which the swap was observed. The composition is the
# claim; the totals are context.
#
# The numbers here churned twice, which is the reason for the precision: an
# earlier draft said 147/3, a later one 150/146/4 over a 48,363-command corpus
# that replayed everything from the repo root. The classifier producing them has
# its own blind spot (a commit message whose markdown backticks parse as command
# substitution), so treat the composition as the claim and the total as context.
#
# It does NOT require `git` adjacent to the subcommand, and that omission is the
# point. It used to (`\bgit\s+worktree\s+remove\b`), which carried into the
# untokenizable fallback the very assumption the parsed route had already been
# fixed for: `git -C <dir> worktree remove <target>` produced no target, so a
# command nothing could tokenize fell OPEN. Cross-model review, 2026-09-06.
# Modelling git's global-option grammar here instead — which options take a
# value — is the open-set claim this file refuses to make in a regex, so the
# assumption is DELETED rather than extended. Anchoring on the subcommand and
# the operation alone can over-match and never under-match, and both readers of
# this pattern (the untokenizable fallback, and the carrier gate) are branches
# where over-blocking is the declared correct side.
_WORKTREE_REMOVE = re.compile(r"\bworktree\s+remove\b")
# Dropping `git` from the pattern above is right for the untokenizable branch and
# WRONG for the carrier branch, which fires on commands that parse perfectly.
# MEASURED: without this, `rg 'worktree remove' -l | xargs wc -l` and
# `ssh box 'ls' && echo 'the worktree remove doc'` — a read-only search and a line
# of prose — both began to block, and `_legacy_targets` then invented the target
# ("Cannot remove worktree 'runbook'"). That is the exact harm this branch exists
# to remove, so the carrier branch keeps a `git` token as a separate conjunct
# instead. It is checked as raw text, not as a parsed executable, because in the
# shapes that branch covers the removal is INSIDE a quoted string and has no
# segment of its own.
_GIT_TOKEN = re.compile(r"\bgit\b")
_NON_SPACE = re.compile(r"\S+")
_SUBCOMMAND = "worktree"
_OPERATION = "remove"

# Executables that CARRY a command string ``analyze`` does not descend into, and
# the shell function-definition syntax, which hides one the same way.
#
# This is a SECOND blind spot, distinct from the one ``untokenizable`` covers:
# `eval '<removal>'`, `ssh box "<removal>"`, `find -exec`, `parallel`, `watch`,
# `script -c` all tokenize PERFECTLY. The parser reads the carrier as the
# executable, skips the segment, finds no target, and the removal is allowed.
# Observed against the pre-parser version: 9 real removals it blocked and the
# parser let through (same local corpus and caveat as above).
#
# This list IS an open set, and unlike the shell-side arms that fact is
# tolerable here, because of the direction it fails in: a carrier absent from
# the list costs a missed block (bad, but no worse than not having the list),
# while every ADDITION only ever routes more commands to the coarse extractor.
# The list grows toward safety, which is why adding an entry is a one-line
# change with no design question attached.
#
# Read that as a claim about DIRECTION, not about cost. The entries present were
# observed cheap on one install's history; that measurement is not something a
# later contributor can repeat, so the safety of an addition rests on the
# argument above — it can only route MORE commands to the coarse extractor —
# and never on a number. Do not add one believing its cost has been checked.
_CARRIER_NAMES = frozenset(
    {"eval", "ssh", "find", "parallel", "watch", "script", "su", "docker", "flock", "xargs"}
)

#: Carriers this set deliberately LACKS — test_carrier_sets fails when a union
#: member is absent without a recorded reason (#2232).
_NOT_A_TEXT_CARRIER = (
    "not a carrier for a raw-text match — `uv run pytest` resolves to `uv` "
    "with a payload the segment walk already sees, and a bare `uv` mention "
    "is not itself dangerous"
)
_NOT_A_NAME_CARRIER = (
    "not a carrier by NAME: `analyze` flattens a shell's `-c` payload, and a file "
    "argument is not text in this command; a shell reading its program from stdin "
    "or a process substitution is a carrier through `_runs_unread_shell_text`"
)
_CARRIER_EXCLUDES: dict[str, str] = {
    **{name: _NOT_A_TEXT_CARRIER for name in (
        # package-manager `run` front-ends — subcommand-gated, not bare-name
        "uv", "uvx", "poetry", "hatch", "pdm", "pipenv", "rye",
    )},
    **{name: _NOT_A_NAME_CARRIER for name in ("bash", "sh", "dash", "zsh", "ksh", "ash")},
    # re-parse launchers beyond the five this set keeps — narrower scope than
    # _REPARSE_CARRIERS: only the spellings seen in worktree-adjacent corpora
    "runuser": "not seen carrying worktree-touching commands; _REPARSE_CARRIERS guards cover it",
    "setpriv": "not seen carrying worktree-touching commands; _REPARSE_CARRIERS guards cover it",
    "chroot": "not seen carrying worktree-touching commands; _REPARSE_CARRIERS guards cover it",
    "systemd-run": "not seen carrying worktree-touching commands; _REPARSE_CARRIERS guards cover it",
    "unshare": "not seen carrying worktree-touching commands; _REPARSE_CARRIERS guards cover it",
    "nsenter": "not seen carrying worktree-touching commands; _REPARSE_CARRIERS guards cover it",
    "pkexec": "not seen carrying worktree-touching commands; _REPARSE_CARRIERS guards cover it",
    "runcon": "not seen carrying worktree-touching commands; _REPARSE_CARRIERS guards cover it",
    "sg": "not seen carrying worktree-touching commands; _REPARSE_CARRIERS guards cover it",
}
# The raw-text half. It stays because it is the only thing that sees a shell
# FUNCTION DEFINITION, which has no executable to resolve.
_COMMAND_CARRIER = re.compile(
    r"(?:^|[\s;&|(])(?:" + "|".join(sorted(_CARRIER_NAMES)) + r")(?:\s|$)"
    r"|[A-Za-z_][A-Za-z0-9_]*\s*\(\s*\)\s*\{"
)

# Programs that can run SHELL TEXT the parser never read. A shell whose program
# comes from stdin is one: through a pipe or a here-string the text sits in
# another command's arguments, or (a here-string's word) in no segment at all.
# So is a process substitution. Two are not. A shell given `-c`, because
# `analyze` flattens that payload. A shell or `source` given a FILE, because the
# removal would be in the file, not in this command's text, so the carrier
# fallback would only mistake a later mention for a target.
#
# A shell fed a HERE-DOCUMENT is counted too, though the parser reads the body:
# segments keep no redirects, so which shell a here-document feeds can only be
# guessed from the raw text, and a guess made once for the whole command exempted
# a piped shell next to it (review, round 1). Counting it costs a refusal when the
# body only mentions the removal; MEASURED at 0 of 29,556 recorded commands.
# Kept in step with `shell_parse._NESTED` by test_carrier_sets.
_SHELLS = frozenset({"bash", "sh", "dash", "zsh", "ksh", "ash"})
_SOURCERS = frozenset({"source", "."})
# Long shell options that take the NEXT word as their value, so that word is not
# the program operand. Short bundles count their `o`/`O` letters instead.
_SHELL_LONG_OPTS_WITH_VALUE = frozenset({"--rcfile", "--init-file"})
# Program operands that are stdin rather than a file.
_STDIN_PROGRAMS = ("/dev/stdin", "/dev/fd/", "/proc/self/fd/")
# `git worktree` operations. Under a word supplier, a first word that is not one of
# these (an `xargs -I` placeholder, a `parallel` slot, an empty word) is read as an
# operation this guard cannot see, and so is any word once a replace-string option is
# present, since a placeholder can be spelled as an operation name.
_WORKTREE_OPERATIONS = frozenset(
    {"add", "list", "lock", "move", "prune", "remove", "repair", "unlock"}
)
# The launchers that can ADD words to the command they run, from stdin or a list.
# `sudo`, `nice`, `timeout` and the like run `git` with exactly the words given.
_WORD_SUPPLIERS = frozenset({"xargs", "parallel"})


def _legacy_targets(cmd: str) -> list[str]:
    """The pre-parser extractor, kept ONLY for the untokenizable fallback.

    Quote-blind — it matches the phrase anywhere and reads the following word as
    a path — which is exactly why it is not the primary route any more. But when
    shlex cannot tokenize the command there is nothing better available, and this
    guard's operation can strand a session, so the coarse reading is the correct
    fail-closed behaviour there rather than a silent allow.
    """
    targets: list[str] = []
    for match in _WORKTREE_REMOVE.finditer(cmd):
        # Tokens are read lazily from the match, not by splitting the whole rest of
        # the command at every match: that was quadratic in the command's length on
        # a hook path (MEASURED 0.41 s at the length cap, and this now also reads
        # each reading from `mention_views`). Same tokens, same order.
        for token_match in _NON_SPACE.finditer(cmd, match.end()):
            token = token_match.group().strip("'\"")
            if not token or token.startswith("-"):
                continue
            targets.append(token)
            break
    return targets


def _view_targets(cmd: str) -> list[str]:
    """`_legacy_targets` over each reading in `mention_views`, SEPARATELY.

    The readings are alternatives, not consecutive text. Given them joined, the
    extractor read past the end of one reading and took the first word of the next as
    the target, so a harmless continued command ending in a quoted mention of the
    operation was refused as a direct removal. Reading each view on its own keeps the
    target inside the reading that named it. Order-preserving, deduplicated.
    """
    return list(dict.fromkeys(t for view in mention_views(cmd) for t in _legacy_targets(view)))

def _extract_worktree_targets(segs: list) -> list[str]:
    """Target paths of every EXECUTED worktree-removal segment.

    Keyed on parsed structure, not on the phrase appearing in the text: the
    segment's resolved executable must be ``git``, its subcommand ``worktree``,
    and the next positional ``remove``. Operands come from ``seg.argv``, which is
    already shlex-dequoted — the old ``rest.split()`` + ``strip("'\\"")`` mangled
    any quoted path containing a space.

    ``analyze`` flattens nested ``bash -c`` bodies, so a wrapped removal is still
    seen; depth is deliberately NOT filtered, because a removal inside
    ``bash -c`` really does execute. It does NOT descend into a command string
    handed to an ordinary executable (``eval``, ``ssh host "…"``, ``find -exec``)
    — see ``_COMMAND_CARRIER`` and the fallback in ``_handle_bash``, which is
    what covers that class.
    """
    targets: list[str] = []
    for seg in segs:
        operands = _removal_operands(seg)
        if operands:
            targets.append(operands[0])  # the removal takes one path
    return targets


def _worktree_words(seg) -> list[str] | None:
    """The words after ``git worktree`` in ``seg``, or ``None`` when ``seg`` is
    not a ``git worktree`` segment.

    ``analyze`` unwraps ``xargs`` to the ``git`` it runs but leaves ``parallel`` as
    the executable, so for a ``parallel`` segment the ``git`` command is read from
    its argv, starting at the first word that names ``git``.
    """
    argv = seg.argv
    if seg.exe == "parallel":
        starts = [i for i, w in enumerate(argv) if os.path.basename(w) == "git"]
        if not starts:
            return None
        argv = argv[starts[0] :]
    elif seg.exe != "git":
        return None
    # The INDEX from the parser's own scan, never `argv.index(_SUBCOMMAND)`:
    # that returns the first token equal to the name, and a global option's
    # operand can BE that name. `git -C worktree worktree remove /tmp/x` anchored on
    # the `-C` operand, so `after_sub[0]` was the literal "worktree" instead of
    # "remove", the segment was skipped, and a real removal was ALLOWED.
    sub_idx = git_subcommand_index(argv)
    if sub_idx is None or argv[sub_idx] != _SUBCOMMAND:
        return None
    return argv[sub_idx + 1 :]


def _removal_operands(seg) -> list[str] | None:
    """The non-flag words after ``git worktree remove`` in ``seg``, or ``None``
    when ``seg`` is not that removal. An EMPTY list is a removal that names no
    worktree — see ``_launcher_unread``."""
    after_sub = _worktree_words(seg)
    if not after_sub or after_sub[0] != _OPERATION:
        return None
    return [token for token in after_sub[1:] if not token.startswith("-")]


def _fed_by_word_supplier(seg) -> bool:
    """Whether ``git`` in ``seg`` runs under ``xargs`` or ``parallel``.

    ``analyze`` strips wrappers from ``argv`` and keeps them in ``raw``, so the
    words of ``raw`` include the wrappers that ran ``git``. Only a wrapper in
    `_WORD_SUPPLIERS` can add the missing worktree or operation; ``sudo git
    worktree remove`` with no path removes nothing. Every word is checked, dequoted
    first since the parser resolves a quoted ``'xargs'`` too, and none ends the
    scan: a wrapper's option value spelled ``git`` (``sudo -u git``) must not hide a
    supplier after it. A word spelled like a supplier anywhere in the segment
    counts, which errs toward refusing.
    """
    return any(os.path.basename(word.lstrip("({!")) in _WORD_SUPPLIERS for word in _raw_words(seg))


def _raw_words(seg) -> list[str]:
    """The words of ``seg.raw``, dequoted the way the shell reads them."""
    try:
        return shlex.split(seg.raw)
    except ValueError:
        return seg.raw.split()


def _substitutes_words(seg) -> bool:
    """Whether a replace-string option (``-I``, ``-i``, ``--replace``) is present, so
    the supplier can rewrite any word of the command, an operation name included. A
    word spelled like the option anywhere in the segment counts, which errs toward
    refusing."""
    return any(
        w in ("-i", "--replace") or w.startswith(("-I", "--replace=")) for w in _raw_words(seg)
    )


def _launcher_unread(segs: list) -> str | None:
    """What a launcher leaves unread in a ``git worktree`` segment it runs, if
    anything: ``"worktree"`` for a removal that names no worktree, ``"operation"``
    for a ``git worktree`` that names no operation. ``None`` otherwise.

    That is how the rest of a removal arrives from outside the text: ``analyze``
    unwraps ``xargs`` (and ``xargs -a``, ``xargs -0``) to the ``git`` it runs, so
    the segment reads ``git worktree remove``, or just ``git worktree``, with the
    rest still to come from stdin or a list. Refused because every direct removal
    is refused, and nothing here can show this one is not a removal.

    Only a segment run under ``xargs`` or ``parallel`` counts. ``git worktree
    remove`` with no path removes nothing (git rejects it), and the same words in
    markdown backticks inside a here-document parse as exactly that segment, which
    is the house style for PR bodies and commit messages. Prose that names the
    removal under ``xargs`` inside a here-document is still refused: the parser
    keeps no here-document state, so it cannot be told from a body a shell runs.
    """
    for seg in segs:
        after_sub = _worktree_words(seg)
        if after_sub is None or not _fed_by_word_supplier(seg):
            continue
        words = [w for w in after_sub if not w.startswith("-")]
        if not words or words[0] not in _WORKTREE_OPERATIONS or _substitutes_words(seg):
            return "operation"
        if words[0] == _OPERATION and len(words) == 1:
            return "worktree"
    return None


def _program_is_unread(operand: str | None) -> bool:
    """Whether a shell program operand is text the parser never read: stdin
    (none given, ``-``, ``/dev/stdin``, ``/dev/fd/N``) or a process substitution,
    which reaches the segment as a word starting with ``(``."""
    if operand is None or operand == "-":
        return True
    return operand.startswith("(") or operand.startswith(_STDIN_PROGRAMS)


def _runs_unread_shell_text(seg) -> bool:
    """Whether ``seg`` runs shell text the parser did not read.

    ``source`` and ``.`` run their first operand, after an optional ``--``. A shell runs its ``-c``
    payload, which ``analyze`` flattens when the bundle starts with ``-``, so
    that shell is not a carrier; the same letter after ``+`` also runs the
    payload but is not flattened, so that shell is. Otherwise a shell reads its
    program from stdin when given ``-s`` or no program operand, and from its first
    operand when there is one. Only the options before that operand are read, so
    a ``-c`` meant for a script is not mistaken for the shell's own.
    """
    if seg.exe in _SOURCERS:
        operands = seg.argv[1:]
        if operands[:1] == ["--"]:
            operands = operands[1:]
        return bool(operands) and _program_is_unread(operands[0])
    if seg.exe not in _SHELLS:
        return False
    args = seg.argv[1:]
    i = 0
    operand = None
    while i < len(args):
        arg = args[i]
        i += 1
        if arg in ("-", "--"):
            operand = args[i] if i < len(args) else None
            break
        if arg.startswith("--"):
            if arg in _SHELL_LONG_OPTS_WITH_VALUE:
                i += 1
            continue
        if not arg.startswith(("-", "+")):
            operand = arg
            break
        bundle = arg[1:]
        if "c" in bundle:
            return arg[0] == "+"
        if arg[0] == "-" and "s" in bundle:
            return True
        i += bundle.count("o") + bundle.count("O")
    return _program_is_unread(operand)


def _carries_a_command(cmd: str, segs: list) -> bool:
    """Whether ``cmd`` hands a command STRING to something ``analyze`` skips.

    Asks the PARSER first, and the raw text only as a fallback. The regex above
    requires the carrier's name to follow the start of the string or one of a few
    separators, so ``/`` did not end the preceding word and a path-qualified
    carrier — ``/usr/bin/find … -exec <removal>`` — matched nothing and the
    removal was allowed. Cross-model review, 2026-09-06.

    Patching the regex would have fixed ``find`` and left the other nine names
    for the next round. ``analyze`` has already resolved and BASENAMED every
    segment's executable by this point, so consulting it closes the whole list at
    once, for every spelling of a path, with no new name to guess. The regex is
    still consulted because a shell function definition has no executable at all.

    A shell or ``source`` that runs text the parser did not read counts too (see
    ``_runs_unread_shell_text``): piping or here-stringing a removal into ``bash``
    puts it in text no segment carries. One given a file does not.
    """
    if any(seg.exe in _CARRIER_NAMES or _runs_unread_shell_text(seg) for seg in segs):
        return True
    return bool(_COMMAND_CARRIER.search(cmd))


def _resolve_path(path: str) -> str:
    """Resolve a path to its absolute, real form."""
    expanded = os.path.expanduser(path)
    return os.path.realpath(os.path.abspath(expanded))


def _archived_notice(cmd: str) -> str | None:
    """The archived-worktree advisory for `cmd`, or None. Never raises:
    `run_guard` fails CLOSED on any exception escaping `main`, so an advisory
    that cannot be computed must degrade to silence here, not to a block on a
    benign command."""
    if worktree_archive_notice is None or hook_output is None:
        return None
    try:
        cwd = os.getcwd()
    except OSError:
        # The session's own cwd is gone (e.g. it sat inside the archived
        # tree). Absolute referrals can still be matched from the root.
        cwd = os.sep
    try:
        return worktree_archive_notice.notice_for_command(cmd, cwd)
    except Exception:  # noqa: BLE001 — advisory only; the verdict is elsewhere.
        return None


def _allow_with_archive_notice(cmd: str) -> int:
    """Allow `cmd`, first telling the session if it names an archived
    worktree (#2406). The notice rides `additionalContext` on stdout (the
    channel exit-0 stderr does not reach) and changes no verdict."""
    notice = _archived_notice(cmd)
    if notice:
        # Emission failure never decides the verdict.
        with contextlib.suppress(Exception):
            hook_output.print_json_bounded(
                {"hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "additionalContext": notice,
                }},
                text_keys=("hookSpecificOutput.additionalContext",),
            )
    return 0


def _find_processes_in_dir(dir_path: str) -> list[int]:
    """Return PIDs (excluding self and parent) with CWD inside dir_path.

    Scans /proc/[0-9]*/cwd symlinks. Each readlink is a single syscall.
    Processes that vanish between enumeration and readlink are silently
    skipped. ~250ms for ~100 processes on this container.

    Excludes own PID and parent PID. The parent is the CC session that
    fired this hook (genesis-hook uses exec, so the hook's ppid IS the
    CC process). Excluding it avoids false positives from the current
    session's own process chain.
    """
    exclude = {os.getpid(), os.getppid()}
    pids: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return pids  # fail-open
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid in exclude:
            continue
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
            # Normalize — readlink may return path with trailing " (deleted)"
            # for processes whose CWD has been removed, but we care about
            # preventing removal, so at PreToolUse time the dir still exists.
            if cwd == dir_path or cwd.startswith(dir_path + "/"):
                pids.append(pid)
        except (OSError, PermissionError, FileNotFoundError):
            continue
    return pids


def _block_with_pids(target: str, pids: list[int]) -> int:
    """Print cross-session block message and return exit code 2."""
    pid_str = ", ".join(str(p) for p in pids[:10])
    if len(pids) > 10:
        pid_str += f" (+{len(pids) - 10} more)"
    print(
        f"BLOCKED: Cannot remove worktree '{target}' — "
        f"{len(pids)} other process(es) have their working directory inside it.",
        file=sys.stderr,
    )
    print(f"PIDs: {pid_str}", file=sys.stderr)
    print(
        "This would brick those sessions. Wait for them to finish or use the lifecycle manager.",
        file=sys.stderr,
    )
    if discarded_write is not None:
        discarded_write.warn()
    return 2


def _block_no_direct_removal(target: str) -> int:
    """Print lifecycle-manager redirect and return exit code 2."""
    print(
        "BLOCKED: Direct worktree removal is disabled.",
        file=sys.stderr,
    )
    print(
        "Worktrees are managed by the lifecycle manager "
        "(scripts/worktree_lifecycle.py) which uses a trash bin "
        "with 7-day recovery.",
        file=sys.stderr,
    )
    print(
        "The lifecycle manager runs daily via cron. To manually trigger: "
        "python scripts/worktree_lifecycle.py --dry-run",
        file=sys.stderr,
    )
    if discarded_write is not None:
        discarded_write.warn()
    return 2


_UNREAD_REASONS = {
    "worktree": (
        "this command has `git worktree remove` under `xargs` or `parallel` with no "
        "worktree after it, so if it runs, the worktree comes from stdin or a list"
    ),
    "operation": (
        "this command has `git worktree` under `xargs` or `parallel` with no "
        "operation written out after it, so if it runs, the operation and the "
        "worktree can come from stdin or a list"
    ),
    "mention": (
        "this command names removing a worktree inside text that a shell or "
        "another program may run (a string passed to `eval`, `ssh` or a similar "
        "carrier, a program a shell reads from stdin, or text the "
        "tokenizer cannot read), and names no worktree after it"
    ),
}


def _block_unread_target(kind: str) -> int:
    """Refuse a removal whose worktree this guard cannot read.

    Each reason states only what the guard saw, because every one of them can
    fire on prose (next to a carrier, or in a here-document the parser reads as
    commands): none names a target or asserts that a removal runs, and the remedy
    for text that is not a command is given.
    The self-CWD and cross-session checks are skipped because there is no path to
    resolve; the refusal is unconditional.
    """
    print(
        f"BLOCKED: {_UNREAD_REASONS[kind]}, so this guard cannot read which "
        "worktree it would remove, or whether it removes one.",
        file=sys.stderr,
    )
    print(
        "Direct worktree removal is disabled: the lifecycle manager "
        "(scripts/worktree_lifecycle.py) cleans worktrees up through a trash bin "
        "with 7-day recovery.",
        file=sys.stderr,
    )
    print(
        "If this text is not a command (a line in a here-document, a message, a "
        "search pattern), write it to a file with the Write tool and pass the file "
        "instead.",
        file=sys.stderr,
    )
    if discarded_write is not None:
        discarded_write.warn()
    return 2


def _handle_bash(data: dict) -> int:
    """Handle Bash tool — intercept `git worktree remove` commands."""
    cmd = data.get("command", "")
    # ONLY the Bash path has a command to report on. The EnterWorktree /
    # ExitWorktree tool paths carry an `action`, not a `command`, so their two
    # refusal sites are deliberately left un-noted: there is no Bash call for a
    # "the whole command was discarded" note to be about. `warn()` degrades to
    # silence when nothing was remembered, so this is safe rather than merely
    # untested.
    if discarded_write is not None:
        discarded_write.remember(cmd)
    if not cmd:
        return 0

    # Cheap pre-gate: cost only. Correctness rests on the parser below, never on
    # this substring — read through `mentions`, so a quote or a line
    # continuation inside the word cannot skip the parse (widen-only).
    if not mentions(cmd, _SUBCOMMAND):
        return _allow_with_archive_notice(cmd)

    # A command shlex cannot tokenize gets the PREVIOUS, coarser reading rather
    # than a silent allow. analyze() degrades to a naive split without SAYING so,
    # so "no removal segment found" and "no removal present" are indistinguishable
    # in its output; untokenizable() is the only way to tell them apart, and this
    # guard covers an operation that can strand a session, so the unreadable case
    # keeps failing CLOSED.
    #
    # The fallback has to use the LEGACY extractor, not the parser: a first cut
    # gated on the regex here and then called the parser anyway, which returned []
    # on precisely the input the parser could not read, so the loop never ran and
    # the command was allowed — a branch whose comment claimed fail-closed while
    # the code fell open. `echo 'it's fine' ; git worktree remove /wt/X` is the
    # shape (an unbalanced quote collapses everything into one echo segment).
    # ONE parse for this hook, per `analyze_checked`'s own contract: the blind
    # spot is asked once here rather than remembered at each probe, which is the
    # shape that has repeatedly shipped guards importing a check they never call.
    segs, blind = analyze_checked(cmd)

    # `blind is not None` joins `untokenizable` as a fail-CLOSED trigger, and the
    # two are different failures. `untokenizable` means shlex could not read the
    # command at all. A blind spot means a BOUND stopped the parse — and
    # `analyze_checked` then returns NO segments rather than the ones it reached,
    # precisely because this guard decides by SEARCHING that list and would read
    # "stopped looking" as "no removal present". Without this branch a removal
    # wrapped past the depth bound parses to [], `_extract_worktree_targets`
    # finds nothing, and a guard whose whole job is blocking allows it — the
    # BLOCK -> ALLOW shape `analyze_checked`'s docstring measured for the guards
    # that already fail closed here. The branch refuses on the assembled text's
    # mention of the operation alone; it needs no target, since every direct removal
    # is refused anyway.
    # `blind.bounds_induced`, NOT `blind is not None`, and the comment above says
    # why without meaning to: it justifies this fallback with "a BOUND stopped the
    # parse — and `analyze_checked` then returns NO segments". That is the whole
    # argument, and it is true of the BOUNDS causes only. A cause that leaves the
    # segments COMPLETE — the parse succeeded, one word of it is unreadable — hands
    # this branch a full segment list and then throws it away for a quote-blind
    # regex over the raw text.
    #
    # MEASURED base-vs-branch when this read `blind is not None`: a `gh pr` whose
    # verb was a variable, with a --body whose PROSE mentions removing a worktree,
    # went ALLOW -> hard BLOCK. Writing a PR body about worktree removal is
    # something sessions do constantly — this one's own body does it — and a hard
    # block on prose is the worst direction available to this guard.
    #
    # A LINE CONTINUATION is the knowing exception: its parse has no segments at all,
    # so prose and a real removal cannot be told apart, and a continued command whose
    # text mentions the operation is refused. Priced, not assumed: MEASURED over
    # 86,684 recorded commands, 0 continued commands reach that refusal, and its
    # remedy (one line) is always performable.
    #
    # `untokenizable` keeps the fallback unchanged: there the tokens really are
    # unreliable. The parsed route below has its own carrier fallback for a removal
    # the parser cannot see, so declining to degrade here is not the same as
    # trusting the parse blindly.
    # No target is needed to refuse: every direct removal is refused whatever it
    # targets (Check 3 below). So a bounds-type blind parse — a line continuation, or
    # a real bound — whose assembled text names the operation is refused outright,
    # with the blind spot's own cause and one-line remedy. Guessing its target from
    # the text instead lent prose words, even from a later command, as the "target"
    # (MEASURED in review), and re-parsing the join is what the blind spot exists to
    # avoid.
    if blind is not None and blind.bounds_induced:
        if not mentions(cmd, _WORKTREE_REMOVE):
            return _allow_with_archive_notice(cmd)
        # Only what is known: the text mentions the operation and cannot be read. The
        # lifecycle-manager redirect is NOT printed here, because the command may be
        # prose that merely mentions a removal, and that text would assert one.
        print(
            f"BLOCKED: this command {blind.cause}, and it mentions removing a "
            f"worktree, so this guard cannot tell whether it removes one or which. "
            f"To proceed: {blind.hint}.",
            file=sys.stderr,
        )
        if discarded_write is not None:
            discarded_write.warn()
        return 2
    # `unread`: why this guard cannot read the worktree a command may remove,
    # as a key of `_UNREAD_REASONS`, or None. Every direct removal is refused
    # whatever it targets, so an unreadable target is refused as well, through
    # `_block_unread_target`. Before this, each branch below fell through to "no
    # target, allow" in exactly those cases.
    unread: str | None = None
    if untokenizable(cmd):
        targets = _legacy_targets(cmd)
        # The coarse reader looks forward from the phrase; a target that arrives
        # BEFORE it (on stdin) or not at all leaves it empty.
        if not targets:
            if mentions(cmd, _WORKTREE_REMOVE, _GIT_TOKEN):
                unread = "mention"
            else:
                unread = _launcher_unread(segs)
    else:
        targets = _extract_worktree_targets(segs)
        if not targets:
            unread = _launcher_unread(segs)
        # The text says a removal and the parser found none, in a command that
        # hands a command STRING to something. That is the carrier class: it
        # tokenizes cleanly, so the probe above cannot see it, and the parser
        # reads the carrier as the executable and skips the segment. Fall back
        # to the coarse extractor rather than allow — this operation strands a
        # session and cannot be undone.
        #
        # Ordered deliberately: the carrier test runs ONLY when the parser found
        # nothing, so a normally-parsed command never touches it, and a mention
        # inside `grep` / `echo` / `git commit -m` is unaffected because no
        # carrier is present.
        #
        # A mention CAN carry one, though — `ssh box 'ls' && echo 'the worktree
        # remove doc'` is prose next to a carrier, and `rg '<phrase>' -l | xargs
        # wc -l` is a read-only search next to one. The `git` token is what
        # separates those from the shapes this branch is for; every carried
        # removal names the executable it is about to run, and none of the
        # mentions above does. MEASURED: five such commands blocked without this
        # conjunct and are allowed with it, while all three carrier controls
        # (`eval`, `ssh`, `find -exec`) keep blocking.
        #
        # The "+2 blocks (0.004%) over 51,052 commands" figure this comment used
        # to carry was measured against a NARROWER pattern and a raw-text-only
        # carrier test, both of which have since widened. It is not re-derivable
        # (the corpus is one install's transcripts) so it has been removed rather
        # than restated for a gate it no longer describes.
        if (
            not targets
            and not unread
            # The view throughout: a word split by quotes or backslashes inside a
            # carried payload still names the removal to the shell that runs it,
            # and the coarse reader must find the target in that same text.
            and mentions(cmd, _WORKTREE_REMOVE, _GIT_TOKEN)
            and _carries_a_command(cmd, segs)
        ):
            targets = _view_targets(cmd)
            # The carrier gate fired and the reader found no word after the
            # phrase. Either the carried text takes its target from outside
            # (`eval 'xargs <removal>'` fed on stdin) or it is not a removal at
            # all; nothing here can tell which, so it is refused either way.
            if not targets:
                unread = "mention"
    if not targets:
        return _block_unread_target(unread) if unread else _allow_with_archive_notice(cmd)

    # Get the current working directory
    cwd = os.getcwd()
    cwd_real = os.path.realpath(cwd)
    for target in targets:
        target_real = _resolve_path(target)

        # Check 1: Self-CWD — would brick this session
        if cwd_real == target_real or cwd_real.startswith(target_real + "/"):
            print(
                f"BLOCKED: Cannot remove worktree '{target}' — "
                f"it is your current working directory.",
                file=sys.stderr,
            )
            print(
                "This would brick the session (every Bash command would "
                "fail with 'Path does not exist').",
                file=sys.stderr,
            )
            if discarded_write is not None:
                discarded_write.warn()
            return 2

        # Check 2: Cross-session — another process is using it
        other_pids = _find_processes_in_dir(target_real)
        if other_pids:
            return _block_with_pids(target, other_pids)

        # Check 3: No conflict — still block, redirect to lifecycle manager
        return _block_no_direct_removal(target)

    # Fallthrough (no targets parsed) — shouldn't happen, but fail-open
    return _allow_with_archive_notice(cmd)


def _handle_exit_worktree(data: dict) -> int:
    """Handle ExitWorktree tool — block action "remove"."""
    action = data.get("action", "")
    if action != "remove":
        return 0  # "keep" is always allowed

    # The session is still in the worktree at PreToolUse time
    cwd = os.getcwd()
    cwd_real = os.path.realpath(cwd)

    # Check for other processes in this worktree
    other_pids = _find_processes_in_dir(cwd_real)
    if other_pids:
        return _block_with_pids(cwd, other_pids)

    # No conflict — still block, redirect to "keep"
    print(
        "BLOCKED: Direct worktree removal is disabled.",
        file=sys.stderr,
    )
    print(
        "Use ExitWorktree with action 'keep' instead. "
        "The lifecycle manager (scripts/worktree_lifecycle.py) handles "
        "cleanup automatically via a trash bin with 7-day recovery.",
        file=sys.stderr,
    )
    return 2


# #2424: the advice below names `.claude/worktrees/` because that is the
# documented location (.claude/skills/genesis-development/references/worktrees.md).
# It is a recommendation, not detection: nothing here matches worktree paths
# or runs git, so git availability cannot change this hook's behaviour.
def _handle_enter_worktree(data: dict) -> int:
    """Handle EnterWorktree tool — hard-block to keep sessions findable.

    EnterWorktree re-roots the live session into a git worktree: the harness
    mints a NEW session id whose transcript is written under a DIFFERENT Claude
    Code project slug (``…<repo>--claude-worktrees-<name>/``), leaving only a
    ``wt-<id>.jsonl`` pointer stub behind in the original project dir. The
    conversation continues seamlessly on screen, but ``/resume`` launched from
    the original directory no longer lists it — the session is, in effect, lost.

    Worktree *isolation* never requires relocating the session, so block
    unconditionally and redirect to non-relocating alternatives. Always returns
    exit code 2 regardless of input (``name`` / ``path`` / empty).
    """
    target = "(auto-named worktree)"
    if isinstance(data, dict):
        target = data.get("name") or data.get("path") or target
    print(
        f"BLOCKED: EnterWorktree is disabled — entering '{target}' would "
        "relocate this session into a worktree and make it unfindable.",
        file=sys.stderr,
    )
    print(
        "Why: the harness re-roots the session and writes its transcript under "
        "a separate '<repo>--claude-worktrees-<name>' project dir, leaving only "
        "a 'wt-<id>.jsonl' stub behind. /resume from the original directory will "
        "no longer list this conversation.",
        file=sys.stderr,
    )
    print("Keep the session findable — do this instead:", file=sys.stderr)
    print(
        "  - Isolated file changes: `git worktree add --no-track .claude/worktrees/<name> "
        "-b <scope>/<desc> origin/main`, then edit via the worktree's ABSOLUTE "
        "paths and test with `PYTHONPATH=<worktree>/src pytest <files>`. Your "
        "session stays in the main repo and in /resume.",
        file=sys.stderr,
    )
    print(
        "  - Parallel isolated work: dispatch a subagent (Agent tool, "
        'isolation="worktree") — the child runs in its own worktree; your '
        "session is untouched.",
        file=sys.stderr,
    )
    print(
        "  - If a worktree-ROOTED session is genuinely wanted, the USER should "
        "launch Claude Code from that directory, so it is findable there from "
        "the start.",
        file=sys.stderr,
    )
    return 2


def main() -> int:
    # EnterWorktree is hard-blocked UNCONDITIONALLY: it relocates the session
    # regardless of arguments or input, so block before any parse that could
    # otherwise fail-open (empty/missing/malformed payload) and let
    # the relocation through. Input is parsed only to name the worktree in the
    # message; failure to parse still blocks.
    if "--enter-worktree" in sys.argv:
        return _handle_enter_worktree(tool_input(read_payload()))

    try:
        # Handlers operate on the tool-input dict (command / action fields).
        data = tool_input(read_payload())

        # Determine mode from CLI args
        if "--exit-worktree" in sys.argv:
            return _handle_exit_worktree(data)
        else:
            return _handle_bash(data)

    except (json.JSONDecodeError, KeyError, OSError):
        pass  # Fail-open

    return 0


if __name__ == "__main__":
    run_guard(main, "worktree_cwd_guard")
