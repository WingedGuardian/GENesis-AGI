#!/usr/bin/env python3
"""Replay this install's real shell commands through a Bash guard and report the
rate at which it blocks them.

Deliberately NOT "the benign-block rate", which is what this line used to say.
The corpus is every command anyone typed here, DANGEROUS ONES INCLUDED, so
nothing in it has been classified as benign — which is why every rate this tool
prints is stamped UNCLASSIFIED. This docstring is also the CLI's --help text, so
the old wording was recreating the exact misreading the rest of the file exists
to prevent, on the most-read surface it has.

The build-session skill's "Acceptance Bar + Measured Rate" asks a change to a Bash guard's
PREDICATE to carry a measured `blocked k/N` figure. That is a CONVENTION, not an
enforced gate — the PR template does not ask for it, no CI job checks it, and the
review-depth check is advisory by design. An earlier draft of this docstring called
it "Rule 5 of the hook contract"; there is no such rule at any ref, the phrase
appeared nowhere but here, and this repo's guard rules are lettered rather than
numbered. It was invented, and citing a gate that does not exist is worse than
citing none, so it is corrected rather than quietly dropped.

The number cannot come from CI in any case: the corpus is built from this install's
own session transcripts, which hold real commands (paths, hostnames, occasionally
secrets passed in argv), so it is never checked in and never leaves the box. That
also bounds what the figure can mean — see below. Before this existed the figure was
produced by a one-off sweep whose only surviving trace is a comment
(git_push_guard.py, the 11,488-command measurement) — the third such one-off, which
is why it is a script now.

    python3 scripts/replay_guard_corpus.py --list
    python3 scripts/replay_guard_corpus.py --guard protected_paths
    python3 scripts/replay_guard_corpus.py --all
    python3 scripts/replay_guard_corpus.py --rebuild --all

WHAT THE NUMBER DOES AND DOES NOT MEAN
--------------------------------------
It measures ONE side: how often a guard blocks a command drawn from ordinary work.
A rate measured on one side of a tradeoff is half a measurement, and a benign-block
rate of 0 reads IDENTICALLY for a correct guard and for an inert one. So this is
never sufficient on its own — every predicate change also ships a positive control
proving the dangerous form still blocks. This script deliberately refuses to print
a verdict, only a rate, so it cannot be mistaken for one.

It is also a REALISM check, not a coverage check: the corpus contains only shapes
someone actually typed here. A construct nobody has typed has no entry and cannot
show up as a false positive, so a clean sweep says nothing about it.

NO GUARD IS REPLAYABLE TODAY
----------------------------
Every entry in GUARDS is `not_replay_safe`, and `replay_safe()` no longer
exists. `--guard` and `--all` refuse with exit 2; what still works is `--list`,
the corpus build, and the citation check below.

The permission used to rest on a declared claim that a guard performs no writes,
no spawns and no network calls, re-derived by walking its imports. That claim
cannot be established by reading. The spelling set is open — aliases, lexical
scopes, decorators, `getattr`, shell redirections, dotted package imports — and
across four review rounds each fix surfaced the next round's miss, including
three fail-opens MEASURED inside the checks themselves: a `safe` boolean no
checker read, shell evidence unbound from the argv actually executed, and
`replay()` reading that boolean without verifying anything. Rather than patch a
fourth time, the walk is deleted and the permission with it. Issue #2036 brings
replay back the other way round — run it where the effects are IMPOSSIBLE, so
nothing has to be proved about the guard at all.

WHAT IS STILL CHECKED, AND WHY THAT PART SURVIVED
--------------------------------------------------
Most guards carry a ReplaySafety record whose prose cites the constructs it
stands on, as `Cite(module, symbol, fragment)`. `verify_declarations()` resolves
each module and symbol and asserts the fragment still occurs in that symbol's
source. For a PYTHON citation the source is tokenized and comments and
docstrings are stripped first, so a fragment cannot go on passing from inside a
comment after the code it described is deleted. For a non-Python citation only
full-line comments are removed — deciding whether a `#` starts a comment is
shell parsing, which this tool does not do — so that guarantee is Python's
alone. `--list` says which, along with the guard that carries no citations at
all.

That claim is CLOSED-SET: there is a finite right answer and the code computes
it. It is also the half that caught real rot — every one of the six line-number
citations in an earlier revision of this table went stale within five days, one
of them landing on a comment about an unrelated timeout — which is why symbol +
fragment replaced line numbers, and why this survived the deletion above.

The checker lives HERE rather than in the test suite, and that placement is the
point: four of the six findings on the first external review were the same
consequence of it living in a test, where "these declarations are checked" held
only while CI happened to run one module.

What this does NOT tell you is what any guard DOES. `--list` prints the limits
from one list (BLIND_SPOTS) so this prose and that output cannot disagree.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import functools
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import tokenize
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

_HOOKS = Path(__file__).resolve().parent / "hooks"
sys.path.insert(0, str(_HOOKS))

_REPO = Path(__file__).resolve().parent.parent
# Outside the repo, per the output-files rule, and because it holds real commands.
_CACHE = Path.home() / ".genesis" / "output" / "guard-corpus.jsonl"
_TRANSCRIPTS = Path.home() / ".claude" / "projects"

_GUARD_TIMEOUT_S = 15


# The bare names the replayable guards import from _HOOKS. Its own comment used to
# say "a name missing here is a silent hole" and then hardcoded two names, while
# `_import_closure` three hundred lines below DERIVED the same set. MEASURED: the
# literal held {hook_input, shell_parse}; the real closures also contain
# discarded_write, audit_jsonl, hook_output and push_allowlist — and
# protected_paths_guard imports discarded_write BY BARE NAME, so
# `_load_guard_from_this_checkout`'s foreign-checkout refusal did not fire for it,
# in exactly the scenario its docstring says arrives silently.
#
# Derived now, so the hole cannot reopen. Lazy because GUARDS is defined later in
# the module and the closure walk reads files.
@functools.cache
def _guard_bare_deps() -> tuple[str, ...]:
    """Every module a replayable guard reaches, by bare name, under _HOOKS."""
    names: set[str] = set()
    for guard in GUARDS.values():
        if guard.py_module:
            names |= set(_import_closure(guard.py_module, _HOOKS))
        for delegate in guard.invokes:
            names |= set(_import_closure(delegate, _HOOKS))
    # The guards' own entry modules are loaded BY PATH, not by bare name, so they
    # are not what the refusal is about.
    entries = {g.py_module for g in GUARDS.values() if g.py_module}
    return tuple(sorted(names - entries))


# ── corpus ───────────────────────────────────────────────────────────────────


class ExtractedCommands(list):
    """The rows `_extract_commands` extracted, plus what the walk could not read.

    A plain `list` subclass so existing callers and test doubles that compare
    the result against a list keep working, while `load_corpus` can tell a
    complete walk from a partial one. A partial result must never be published
    as the cache: later runs would read it as the whole corpus and report zero
    drift for files they never saw.
    """

    def __init__(
        self,
        rows: object = (),
        *,
        skipped_files: int = 0,
        skipped_dirs: int = 0,
    ) -> None:
        super().__init__(rows)  # type: ignore[arg-type]
        self.skipped_files = skipped_files
        self.skipped_dirs = skipped_dirs

    @property
    def unreadable_files(self) -> int:
        return self.skipped_files

    @property
    def unreadable_dirs(self) -> int:
        return self.skipped_dirs

    @property
    def skipped(self) -> int:
        return self.skipped_files + self.skipped_dirs

    @property
    def incomplete(self) -> bool:
        return bool(self.skipped_files or self.skipped_dirs)

    @property
    def complete(self) -> bool:
        return not self.incomplete


def _skip_summary(skipped_files: int, skipped_dirs: int) -> str:
    """`1 unreadable file skipped and 2 unreadable directories skipped`."""
    parts: list[str] = []
    if skipped_files:
        parts.append(f"{skipped_files} unreadable file{'' if skipped_files == 1 else 's'} skipped")
    if skipped_dirs:
        noun = "directory" if skipped_dirs == 1 else "directories"
        parts.append(f"{skipped_dirs} unreadable {noun} skipped")
    return " and ".join(parts)


def _extract_commands() -> ExtractedCommands:
    """Every Bash `input.command` in this install's transcripts, deduped.

    Streams line by line: the transcript tree is multi-gigabyte and grows without
    bound, so it is never read whole. Sizes are stated relatively on purpose —
    MEASURED on this install 2026-09-10 the tree was 6.0 GB across 11,624 files
    and yielded 140,293 unique pairs; the same figures read ~1.4 GB / 51,052 five
    days earlier, so any absolute number written here is stale on arrival. What
    the design depends on is the SHAPE (unbounded growth, a host that may be
    swapless), not the magnitude.

    Files that cannot be opened (or fail mid-read) and directories the walk
    cannot list are COUNTED, not silently skipped, and reported on stderr.
    The walk is `os.walk` with an `onerror` hook rather than `Path.rglob` for
    the reason `_cache_provenance` already records: `rglob` swallows a scandir
    failure and yields a short list and nothing else. `load_corpus` refuses to
    publish a result whose `incomplete` is set.
    """
    seen: set[tuple[str, str]] = set()
    skipped_files = 0
    skipped_dirs = 0

    def _unreadable_dir(_exc: OSError) -> None:
        nonlocal skipped_dirs
        skipped_dirs += 1

    files: list[Path] = []
    for root, _dirs, names in os.walk(_TRANSCRIPTS, onerror=_unreadable_dir, followlinks=False):
        for name in names:
            if name.endswith(".jsonl"):
                files.append(Path(root, name))
    files.sort()
    for n, path in enumerate(files, 1):
        if n % 200 == 0:
            print(f"  … {n}/{len(files)} files, {len(seen)} unique commands", file=sys.stderr)
        try:
            handle = path.open(errors="replace")
        except OSError:
            skipped_files += 1
            continue
        try:
            with handle:
                for line in handle:
                    if '"Bash"' not in line:  # cheap pre-filter; correctness is below
                        continue
                    try:
                        rec = json.loads(line)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(rec, dict):
                        # A JSON line containing "Bash" but shaped as, say, ['Bash'].
                        # Every other malformed record here is skipped; this one
                        # raised AttributeError and killed a multi-gigabyte walk outright.
                        continue
                    msg = rec.get("message")
                    if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
                        continue
                    for block in msg["content"]:
                        if not isinstance(block, dict) or block.get("type") != "tool_use":
                            continue
                        if block.get("name") != "Bash":
                            continue
                        inp = block.get("input")
                        if not isinstance(inp, dict):
                            continue  # a schema change could make this a str or list
                        cmd = inp.get("command")
                        if isinstance(cmd, str) and cmd.strip():
                            # The cwd the command was actually typed in. Guards that
                            # ask "am I in a worktree?" answer differently here than
                            # at the repo root, so replaying without it measures a
                            # situation that never happened.
                            cwd = rec.get("cwd")
                            seen.add((cmd, cwd if isinstance(cwd, str) else ""))
        except OSError:
            # A read failure part-way through a file (rotation, I/O error):
            # commands already taken from it stay, but the file counts as
            # skipped so the walk is marked incomplete rather than partial-silent.
            skipped_files += 1
            continue
    result = ExtractedCommands(sorted(seen), skipped_files=skipped_files, skipped_dirs=skipped_dirs)
    if result.incomplete:
        print(
            f"WARNING: corpus extraction is incomplete: "
            f"{_skip_summary(skipped_files, skipped_dirs)} "
            f"({len(files)} transcript files listed, {len(seen)} unique commands "
            "extracted) — the partial result will not be published as a complete cache",
            file=sys.stderr,
        )
    return result


def _normalise_extracted(extracted: object) -> ExtractedCommands:
    """Coerce an `_extract_commands` result to `ExtractedCommands`.

    The real function returns one. Test doubles historically returned a plain
    list (complete, no skips) and some may return `(rows, skipped_files)` or
    `(rows, skipped_files, skipped_dirs)`; accepting those shapes keeps a
    double from being unpacked as if it were rows. An unrecognised shape is
    treated as complete rows only when it is a plain list.
    """
    if isinstance(extracted, ExtractedCommands):
        return extracted
    if isinstance(extracted, tuple):
        if len(extracted) == 2:
            rows, skipped_files = extracted
            return ExtractedCommands(
                rows,
                skipped_files=int(skipped_files),
                skipped_dirs=0,  # type: ignore[arg-type]
            )
        if len(extracted) >= 3:
            rows, skipped_files, skipped_dirs = extracted[:3]
            return ExtractedCommands(
                rows,  # type: ignore[arg-type]
                skipped_files=int(skipped_files),
                skipped_dirs=int(skipped_dirs),
            )
        return ExtractedCommands(extracted)  # type: ignore[arg-type]
    skipped_files = int(getattr(extracted, "skipped_files", 0) or 0)
    skipped_dirs = int(getattr(extracted, "skipped_dirs", 0) or 0)
    return ExtractedCommands(
        list(extracted),  # type: ignore[arg-type]
        skipped_files=skipped_files,
        skipped_dirs=skipped_dirs,
    )


def load_corpus(*, rebuild: bool = False) -> list[tuple[str, str]]:
    """The corpus as (command, cwd) pairs.

    A v1 cache held bare command strings with no cwd. Rather than silently
    replaying those from the repo root — the very defect this format change
    fixes — a legacy cache is detected and rebuilt, so a stale file cannot
    masquerade as a valid measurement.
    """
    if _CACHE.exists() and not rebuild:
        _harden(_CACHE)
        # Whether the cache was READ at all, kept separate from what it held. The
        # unreadable branches used to signal themselves by stuffing `[None]` into
        # `rows`, which then fell into the v1-format check below — so a cache
        # truncated by an interrupted rebuild printed its true cause AND a second
        # line asserting a false one ("cache predates the cwd field"), sending a
        # reader after a format migration that does not exist. Recovery was right
        # in every case; only the stated cause was wrong, in a file whose whole
        # argument is that a false diagnostic is worse than none.
        readable = True
        rows: list = []
        try:
            with _CACHE.open() as f:
                rows = [json.loads(line) for line in f if line.strip()]
        except ValueError as exc:
            # A cache truncated by an interrupted rebuild. Say what and where,
            # and rebuild — the previous behaviour was a bare JSONDecodeError
            # from inside a comprehension, naming neither.
            print(
                f"corpus cache is corrupt ({exc}) — rebuilding {_CACHE}",
                file=sys.stderr,
            )
            readable = False
        except OSError as exc:
            # The cache existed at the `exists()` check above and does not now.
            # That is not a rare race: the daily genesis-disk-hygiene timer prunes
            # this very file at 45 days, and nothing coordinates the two — so a
            # rebuild is the CORRECT answer, and it is already the answer every
            # other unusable-cache branch gives. A lock spanning load and prune
            # would be the wrong size for a file whose whole property is that it
            # is regenerable.
            print(
                f"corpus cache became unreadable ({exc}) — rebuilding {_CACHE}",
                file=sys.stderr,
            )
            readable = False
        if not readable:
            pass  # the branch above already named the real cause
        elif any(r is None or isinstance(r, str) for r in rows):
            print(
                "cache predates the cwd field (v1) — rebuilding, because "
                "replaying it would measure the wrong directory",
                file=sys.stderr,
            )
        elif not all(
            isinstance(r, list) and len(r) == 2 and all(isinstance(x, str) for x in r) for r in rows
        ):
            # A row that is valid JSON but the wrong SHAPE. `42` or `["one"]`
            # crashed the loader; worse, a `{"command": …, "cwd": …}` object
            # unpacked to the literal pair ("command", "cwd") and produced a
            # confident measurement of two words nobody typed. Rebuild, which is
            # the same answer the v1 branch above already gives.
            print(
                "cache rows are not (command, cwd) string pairs — rebuilding "
                f"{_CACHE} rather than measuring a shape nobody wrote",
                file=sys.stderr,
            )
        else:
            return [(c, w) for c, w in rows]
    print("building corpus from transcripts (streaming)…", file=sys.stderr)
    # Stamped BEFORE the walk, and written onto the cache after the replace
    # below, because the cache's mtime is read as PROVENANCE by
    # `_cache_provenance` and `os.replace` would set it to the WRITE — the
    # walk's END. A transcript appended at minute 3 of a twenty-minute walk then
    # carries an mtime EARLIER than the cache and reads as "unchanged", over a
    # corpus that provably does not contain it. MEASURED: a file appended 2s
    # into a walk reported `0 of 1 transcript files have changed since`, which
    # is the strongest currency claim available, from a cache known to be short.
    # Stamping the START errs the other way — anything touched during the build
    # is reported as drift — and over-reporting drift is the honest direction.
    walk_started = time.time()
    cmds = _normalise_extracted(_extract_commands())
    if cmds.incomplete:
        # Refuse to publish a partial walk as the cache. `_extract_commands`
        # already printed the shortfall; repeat it here with the consequence
        # attached, because this is the branch that decides what later runs
        # will read as complete. Returning the rows keeps the current run
        # usable as a disclosed partial measurement; leaving any previous
        # cache's CONTENTS untouched keeps the last complete one intact.
        print(
            f"WARNING: corpus build is incomplete "
            f"({_skip_summary(cmds.skipped_files, cmds.skipped_dirs)}) — "
            f"refusing to publish {_CACHE} as a complete cache; "
            "no cache is marked complete for this build",
            file=sys.stderr,
        )
        # Harden any retained cache before returning. `--rebuild` skipped the
        # load-path `_harden` above, and this return keeps the previous cache,
        # so without this a legacy 0644 cache — verbatim commands, possibly
        # secrets — stays world-readable merely because a transcript could
        # not be opened. Preserving its contents must not bypass the existing
        # permission repair; tightening the mode marks nothing complete.
        if _CACHE.exists():
            _harden(_CACHE)
            # `_harden` warns on failure but cannot be the last word here:
            # a cache owned by another user at 0644 makes `chmod` fail, and
            # returning normally would leave that readable file in place
            # while the run presents as a rebuild. Verify the ACTUAL mode;
            # if it is still loose, remove the retained cache (regenerable
            # by construction, unlike the transcripts it is derived from), and if
            # even that fails, fail closed rather than finish normally.
            try:
                loose = bool(_CACHE.stat().st_mode & 0o077)
            except FileNotFoundError:
                loose = False
            except OSError:
                loose = True
            if loose:
                try:
                    _CACHE.unlink()
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    raise RuntimeError(
                        f"incomplete rebuild left {_CACHE} readable beyond 0600 "
                        f"and it could not be removed ({exc}); refusing to "
                        "finish as a normal rebuild with it in place"
                    ) from exc
                else:
                    print(
                        f"WARNING: removed {_CACHE}: it remained readable "
                        "beyond 0600 after a failed tightening",
                        file=sys.stderr,
                    )
        return cmds
    _CACHE.parent.mkdir(parents=True, exist_ok=True)
    # Create it 0600 BEFORE writing, not after: the corpus is verbatim command
    # lines from real sessions and demonstrably contains secrets passed in argv
    # (an inline `SSHPASS=…` was found in it), so it must never exist even
    # briefly at the default 0644.
    # Written to a sibling and renamed, so the cache is only ever replaced
    # ATOMICALLY. The build walks the whole transcript tree and takes minutes;
    # interrupting it
    # used to leave a truncated final line, and the next load then died inside a
    # list comprehension with a JSONDecodeError that named neither the cache nor
    # the remedy. The tool stayed dead until someone deleted the file by hand.
    # A UNIQUE temp per rebuild. A fixed `<cache>.tmp` is shared state: two
    # concurrent rebuilds opened the same path, the second O_TRUNC'd the inode
    # the first was still writing, and the first's os.replace then died
    # FileNotFoundError after minutes of work. mkstemp is O_EXCL, so the name
    # cannot collide, and 0600 by construction.
    #
    # dir=_CACHE.parent deliberately, NOT the default temp root: on this box
    # TMPDIR points at Claude Code's working temp, which a watchdog kills
    # sessions over when it fills, and a corpus rebuild is exactly the fill. It
    # also keeps the temp on the same filesystem, which is what makes os.replace
    # atomic rather than a copy.
    fd, tmp_name = tempfile.mkstemp(dir=_CACHE.parent, prefix=_CACHE.name + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        # mkstemp already creates at 0600. Asserted on the fd anyway: this is the
        # one file whose mode is a security control, so it is measured here
        # rather than inherited from a documented promise.
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            for pair in cmds:
                f.write(json.dumps(pair) + "\n")
            f.flush()
            # Stamp the still-open fd, BEFORE the replace. `os.replace`
            # preserves the source inode's mtime, so the provenance stamp
            # travels atomically with the content it describes. Doing it as a
            # second `os.utime(_CACHE, …)` after the replace is a separate
            # operation on a named path, and two concurrent rebuilds can
            # interleave replace/utime so that one run's corpus ends up wearing
            # the other's later start time — under-reporting drift, the one
            # direction the comment above rules out. Concurrent rebuilds are not
            # hypothetical here; the mkstemp comment below records a real
            # collision.
            os.utime(f.fileno(), (walk_started, walk_started))
        os.replace(tmp, _CACHE)
    except BaseException:
        # Leave no orphan behind, but do NOT sweep sibling temps: a delete loop
        # over a directory outside the repo is a worse hazard than one stray file.
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    # Report the mode the file ACTUALLY carries. A hard-coded "(mode 0600)" is
    # how the bug above stayed invisible: the line claimed a mode nothing had
    # verified, on a file that demonstrably holds secrets.
    # (The walk-start stamp is applied to the temp fd above, before the replace,
    # so there is no second operation here to fail or to race. Side effect,
    # stated: an earlier mtime means the disk-hygiene retention prune reaches
    # this file sooner by the build's duration — minutes against a 45-day window.)
    mode = stat.S_IMODE(_CACHE.stat().st_mode)
    print(
        f"cached {len(cmds)} unique commands -> {_CACHE} (mode {mode:04o})",
        file=sys.stderr,
    )
    return cmds


def _harden(path: Path) -> bool:
    """Tighten an existing cache written before the 0600 default.

    Returns whether the path is now held to at most `0600` (or is gone).
    Callers that retain the file past this point — the incomplete-rebuild
    return in particular — must not treat a failed repair as success: the
    cache holds verbatim commands, possibly secrets.
    """
    try:
        if path.stat().st_mode & 0o077:
            path.chmod(0o600)
            print(f"tightened {path} to 0600 (it held real commands)", file=sys.stderr)
        return True
    except FileNotFoundError:
        return True
    except OSError as exc:
        # NOT silent. Swallowing this means reading and replaying from a
        # world-readable file full of real commands while saying nothing.
        print(f"WARNING: could not tighten {path} ({exc})", file=sys.stderr)
        return False


def _cache_provenance() -> str | None:
    """How old the cache is, and how far the transcript tree has moved since it.

    Returned rather than printed, and printed BESIDE the corpus size rather than
    logged at load time, for the reason the caveat line already gives: the number
    is what gets pasted into a PR body, so anything qualifying it has to travel
    alongside it. A stderr note does not survive a copy-paste of stdout.

    THIS DOES NOT REBUILD, and the asymmetry with `load_corpus`'s other branches
    is deliberate. Those rebuild because the cache cannot be READ — corrupt, v1,
    wrong row shape — so there is nothing to return. A stale cache reads fine and
    is simply SHORTER than the tree; the measurement it supports is valid for the
    rows it holds. The defect being fixed here is the SILENCE, not the staleness.

    Nor is there a staleness THRESHOLD. A strict one (any transcript newer than
    the cache) fires on literally every run, because the newest transcript is
    always the caller's own session and is seconds old — MEASURED, the whole tree
    was 12,025 files and the newest had been touched 0.1s earlier. A tolerant one
    would need a bound in days or files that nothing here can justify, and this
    file's own rule is not to publish a limit it cannot name the budget for.

    Costs one os.walk + stat sweep over the transcript tree: MEASURED 0.32-0.51s across
    12,025 files, against a replay that runs for minutes and a rebuild that walks
    the same tree reading every byte of it.
    """
    try:
        built = _CACHE.stat().st_mtime
    except FileNotFoundError:
        # No cache at all. Say nothing rather than invent a date — and note the
        # docstring's "just built from scratch" reading is NOT reachable from
        # main(), which calls this after load_corpus() has always left a cache
        # behind. By then an absent cache means the disk-hygiene prune won a
        # race, which is a real event and not a fresh build.
        return None
    except OSError as exc:
        # It EXISTED at the stat and could not be read. Distinguished from the
        # absent case above because the remedies differ and, more importantly,
        # because returning None here would delete the qualifier entirely — the
        # same silence this whole function exists to remove, one level up.
        # `exc.strerror`, never `{exc}`: an OSError's str() embeds the absolute
        # filename, and THIS line is printed to stdout specifically so it travels
        # with the number into a PR body. The repo's own rule is that no
        # /home/<user> path reaches a public surface, so the one message most
        # likely to be pasted must not carry one. The stderr warnings elsewhere
        # in this file do print the path, deliberately: stderr is the operator's
        # channel, not the published one.
        return (
            f"cache present but unreadable ({exc.strerror or type(exc).__name__}), "
            "so its age and drift are unknown"
        )

    try:
        # UTC, not localtime, and NOT %Z. This string is printed to stdout for
        # the express purpose of being pasted into a PR body, so it is a PUBLIC
        # surface — and %Z renders the operator's timezone abbreviation while
        # localtime renders the hour they were at the machine. That is the
        # INDIRECT personal context the repo's privacy rule names directly
        # (region, schedule), leaking from the branch that runs every time
        # rather than from an error path. The rest of this repo's %Z call sites
        # render to the OWNER's own Telegram or dashboard, where local time is
        # the entire point; this one does not. UTC keeps every property the line
        # needs — an absolute, comparable build instant — and discloses neither.
        stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(built))
    except (OSError, OverflowError, ValueError) as exc:
        # `localtime` raises on a timestamp outside the platform's range. Left
        # uncaught it would abort a run that has already paid for a full corpus
        # load — minutes of work discarded to render one advisory line.
        # Same reasoning as the branch above — stdout, so no filename.
        detail = getattr(exc, "strerror", None) or type(exc).__name__
        return f"cache mtime {built!r} cannot be rendered ({detail}), so its age is unknown"

    if built > time.time():
        # A future mtime means the clock moved — an NTP step back, a restore
        # from a host that was ahead. It must be REPORTED, never absorbed:
        # clamping the age to zero and comparing every transcript against a
        # future instant yields "0 minutes ago" and "0 of N changed", which is
        # the strongest currency claim available produced by a broken input.
        # No slack constant: on one filesystem a future mtime is not jitter.
        return (
            f"cache mtime is {stamp}, in the FUTURE — the clock moved, so age and drift are unknown"
        )

    age_s = time.time() - built
    if age_s < 3600:
        age = f"{age_s / 60:.0f} minutes ago"
    elif age_s < 86400:
        age = f"{age_s / 3600:.1f} hours ago"
    else:
        age = f"{age_s / 86400:.1f} days ago"

    total = newer = unreadable_files = 0
    unreadable_dirs = 0

    def _unreadable_dir(_exc: OSError) -> None:
        nonlocal unreadable_dirs
        unreadable_dirs += 1

    # os.walk with an explicit `onerror`, NOT Path.rglob. MEASURED on CPython
    # 3.12: `Path.walk` swallows a scandir failure whenever `on_error` is None
    # and `rglob` exposes no hook at all, so one unreadable subdirectory yields
    # a SHORT file list and raises nothing — the denominator silently shrinks
    # and the line then reports a confident count of a tree it only partly saw.
    # That is the truncated-read failure this file refuses everywhere else.
    for root, _dirs, files in os.walk(_TRANSCRIPTS, onerror=_unreadable_dir, followlinks=False):
        for name in files:
            if not name.endswith(".jsonl"):
                continue
            total += 1
            try:
                if os.stat(os.path.join(root, name)).st_mtime > built:
                    newer += 1
            except OSError:
                # Rotated between the walk and the stat. COUNTED, not skipped:
                # a silent skip can only make the drift read LOW, and low reads
                # as "the cache is current" — the one conclusion the evidence
                # does not support.
                unreadable_files += 1

    if not total:
        if unreadable_dirs:
            return f"cache built {stamp} ({age}); the transcript tree could not be read, so drift is unknown"
        return f"cache built {stamp} ({age}); no transcripts found, so drift is unknown"

    blind = ""
    if unreadable_dirs or unreadable_files:
        missed = []
        if unreadable_dirs:
            missed.append(
                f"{unreadable_dirs} unreadable director{'y' if unreadable_dirs == 1 else 'ies'}"
            )
        if unreadable_files:
            missed.append(
                f"{unreadable_files} unreadable file{'' if unreadable_files == 1 else 's'}"
            )
        blind = (
            f" — {' and '.join(missed)} skipped, so BOTH counts are floors "
            "and the real ratio may be higher or lower"
        )
    return (
        f"cache built {stamp} ({age}); "
        f"{newer} of {total} transcript files have changed since{blind}"
    )


# ── guard invocation ─────────────────────────────────────────────────────────
#
# Two modes, because the guards genuinely have two shapes. Both are the shape the
# existing tests already use, so a disagreement between this harness and the suite
# would be a bug in one of them, not a third opinion.


# Commands whose recorded directory no longer exists are replayed from the repo
# root, which is a SUBSTITUTED cwd — counted here so the report can say so rather
# than quietly folding them into the rate.
_SUBSTITUTED_CWD = {"n": 0}


def _effective_cwd(cwd: str) -> str:
    """The recorded cwd if it still exists, else the repo root (counted)."""
    if cwd and os.path.isdir(cwd):
        return cwd
    _SUBSTITUTED_CWD["n"] += 1
    return str(_REPO)


def _payload(cmd: str, cwd: str) -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "cwd": cwd,
    }


def _run_python_guard(module_name: str, cmd: str, cwd: str) -> bool:
    """True if the guard BLOCKS. Imports once, then calls main() in process.

    `main()` returns the intended exit code (0 allow / 2 block) — `run_guard` only
    wraps it to convert a crash into a block, so calling main() directly is the
    same verdict without a process spawn. The guard binds `read_payload` at import
    (`from hook_input import read_payload`), so the patch has to land on the GUARD
    module's attribute, not on hook_input's.

    NO WALL-CLOCK BOUND on this path, unlike `_run_shell_guard`'s
    `timeout=_GUARD_TIMEOUT_S` — an in-process call cannot be interrupted the way
    a subprocess can. That is a property of THIS HARNESS, not of any guard: every
    `subprocess.run` in the guards replayed here carries its own `timeout=`. The
    distinction matters because an earlier version of the git_push refusal stated
    the harness's limitation as if it were a defect in that guard, which is the
    false-evidence failure this table exists to avoid.
    """
    mod = _run_python_guard._loaded.get(module_name)  # type: ignore[attr-defined]
    if mod is None:
        mod = _load_guard_from_this_checkout(module_name)
        _run_python_guard._loaded[module_name] = mod  # type: ignore[attr-defined]
    here = _effective_cwd(cwd)
    payload = _payload(cmd, here)
    # THREE ambient channels reach these guards, and all three are captured here
    # as PURE READS before anything is mutated. Nothing between this point and
    # the `try` may raise: a mutation applied outside the try has no `finally` in
    # scope, so it would leak for the rest of the process. `os.getcwd()` is
    # exactly such a raiser — it fails when the invocation directory has been
    # deleted, which is not exotic in a harness whose subject is worktrees being
    # removed.
    #
    #   1. read_payload — the guard binds it at import
    #      (`from hook_input import read_payload`), so the patch has to land on
    #      the GUARD module's attribute, not on hook_input's.
    #   2. the process cwd — these guards call os.getcwd() DIRECTLY
    #      (worktree_cwd_guard's self-brick check, the routing guard's repo
    #      resolution) rather than reading the payload's cwd field, so the
    #      process has to move too or the threading would be cosmetic.
    #   3. sys.argv — worktree_cwd_guard.main() selects its Enter/ExitWorktree
    #      classifiers on `"--enter-worktree" in sys.argv`, so ANY argv the host
    #      happens to carry reaches it, and `--enter-worktree` makes every row
    #      block. Not hypothetical for an imported caller: replay() is a
    #      supported API, so the host's argv is whatever ITS operator typed.
    #      Pinned to the guard's PRODUCTION argv, which for the Bash path is the
    #      bare script path — .claude/settings.json wires both in-process guards
    #      as `genesis-hook hooks/<name>.py` with no flags, and only the separate
    #      Enter/ExitWorktree wirings pass any.
    #
    # argv is restored by SLICE ASSIGNMENT rather than rebinding, and the
    # snapshot is a copy. Rebinding `sys.argv` is invisible to a guard that
    # captured the list itself — `from sys import argv`, or a module-level
    # `_ARGV = sys.argv` — which would silently keep seeing the HOST's argv and
    # defeat the pin with no signal. No guard in scripts/hooks/ spells it that
    # way today; slice assignment means one written that way tomorrow is still
    # covered.
    original = getattr(mod, "read_payload", None)
    prior = os.getcwd()
    prior_argv = list(sys.argv)
    try:
        mod.read_payload = lambda: payload  # type: ignore[assignment]
        sys.argv[:] = [str(_HOOKS / f"{module_name}.py")]
        os.chdir(here)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = mod.main()
        return code == 2
    except SystemExit as exc:  # a guard that exits directly rather than returning
        return exc.code == 2
    # DELIBERATELY no `except Exception`. Catching it here returned True, which
    # is the right VERDICT — run_guard converts a crash to a block for these
    # fail-closed guards — but it consumed the exception, so _probe recorded
    # crashed=False and the run printed a clean, quotable rate. An ImportError
    # crashes every row and reported 100.00% with no warning at all, while
    # _probe's own docstring promised crashes were reported. Letting it
    # propagate reaches _probe, which produces (blocked=True, crashed=True):
    # same numerator, disclosed.
    finally:
        # ORDER IS LOAD-BEARING, and getting it wrong was MEASURED to corrupt a
        # run silently. The restores that CANNOT throw go first; os.chdir CAN
        # throw (the prior directory may have been removed while the guard ran)
        # and so goes last, wrapped. With chdir first and unwrapped, one raising
        # restore abandoned the two below it — leaving the patched lambda
        # installed, so every LATER row was classified against this row's
        # payload while _probe recorded the whole thing as a single crash. A
        # wrong number that discloses one crash is exactly the outcome this file
        # exists to prevent.
        sys.argv[:] = prior_argv
        # Unconditional. If a guard ever lacks the attribute, restoring only on
        # the not-None branch leaves the patched lambda installed on the module
        # for the rest of the process — every later command would then be
        # classified against this command's payload.
        if original is not None:
            mod.read_payload = original
        else:
            with contextlib.suppress(AttributeError):
                delattr(mod, "read_payload")
        with contextlib.suppress(OSError):
            os.chdir(prior)


def _load_guard_from_this_checkout(module_name: str):
    """Load a guard from THIS harness's hooks directory, or refuse.

    `__import__(module_name)` returns whatever is already in `sys.modules` under
    that bare name. A host process that imported `protected_paths_guard` — or one
    of its bare-named dependencies — from ANOTHER checkout first therefore gets
    that module back, and the harness reports a rate for the changed guard while
    having measured the unchanged one. The scenario is not exotic: `replay()` is a
    supported API and worktree-based guard development is the reason to call it,
    so the wrong answer arrives exactly when the answer matters most, silently.

    Two halves, because loading the target by path is not sufficient on its own:
    the guards import their dependencies by BARE NAME (`from hook_input import
    read_payload`), which resolves through `sys.path` and would still pick up a
    foreign entry. So a pre-existing dependency from outside this checkout is a
    REFUSAL rather than something to work around — a measurement of the wrong
    code is the failure this whole file exists to prevent, and it cannot be
    disclosed after the fact because nothing downstream can tell.
    """
    path = _HOOKS / f"{module_name}.py"
    if not path.is_file():
        raise SystemExit(f"guard module not found in this checkout: {path}")

    for dep in _guard_bare_deps():
        existing = sys.modules.get(dep)
        if existing is None:
            continue
        dep_file = getattr(existing, "__file__", None)
        if dep_file is None or Path(dep_file).resolve().parent != _HOOKS:
            raise SystemExit(
                f"REFUSED: '{dep}' is already imported from {dep_file!r}, which is "
                f"not this harness's {_HOOKS}. The guards import it by bare name, "
                "so replaying now would measure another checkout's code and report "
                "the number as this one's. Run the harness in a process that has "
                "not already imported the hook modules."
            )

    spec = importlib.util.spec_from_file_location(f"_rgc_{module_name}", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"could not load a module spec for {path}")
    mod = importlib.util.module_from_spec(spec)
    # Registered under a HARNESS-PRIVATE name, never the bare one: claiming the
    # bare name would make this harness the thing that poisons a host process's
    # import cache for everyone else.
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    loaded = getattr(mod, "__file__", None)
    if loaded is None or Path(loaded).resolve() != path.resolve():
        raise SystemExit(f"loaded {module_name} from {loaded!r}, expected {path}")
    return mod


_run_python_guard._loaded = {}  # type: ignore[attr-defined]


# ── replay safety, declared per guard ────────────────────────────────────────
#
# This replaced a pair of prose comments that reasoned about WHICH GUARD was in
# the table below. That shape was defeated in review, twice, and the second time
# is the instructive one: `bash_safety` IS in the table and DELEGATES to
# `git_discard_guard`, which was not — so excluding a guard by absence excluded
# nothing, because the side effect arrived through a CALLER. A comment cannot be
# defeated that way once what it governs is permission to run at all.
#
# The default is REFUSAL. A guard added later by someone who did not think about
# side effects is refused until they do, which is the one case a denylist can
# never cover.


class DeclarationError(Exception):
    """A citation that cannot be resolved at all, as distinct from one that
    resolves and no longer matches. Raised rather than returned because a
    caller that cannot find the file has nothing to compare."""


class Cite(NamedTuple):
    """One piece of evidence, in a form a test can re-resolve.

    `why` is prose, and prose about code rots silently. Every line number in the
    first revision of this table had drifted within five days — one of them onto
    a comment about an unrelated cap — while the sentences around them still read
    as verified. A Cite is the same evidence stated so a checker can go and look:
    find `symbol` in `module`, and assert `fragment` still occurs inside it.

    `fragment` is VERBATIM. Never elided, never reflowed — an ellipsis makes the
    claim unresolvable, which is the failure mode this record exists to remove.
    (One declaration cited `["git", "-C", cwd, "stash", "create", …]`; the source
    reads `["git", "-C", cwd, "stash", "create", "git-discard-guard snapshot"]`,
    and nothing could have told them apart.)

    `symbol` is None for a file-level fragment — a shell script has no Python
    symbol to scope to — and then the fragment need only occur somewhere in the
    file.

    An EMPTY `fragment` means "this symbol still exists", and nothing more. Some
    evidence is a claim about absence ("_block_with_pids returns 2 on every
    branch"), which no substring can carry; pinning the NAME at least fails when
    the referent is renamed away, and overclaiming it as behaviour would be the
    prose problem again in a machine-readable wrapper.
    """

    module: str  # a module basename under scripts/hooks/, or a repo-relative path
    symbol: str | None
    fragment: str


@dataclass(frozen=True)
class ReplaySafety:
    """Whether replaying a guard once per corpus row is safe, and the evidence.

    Deliberately not "51,052 times", which is what this line used to say. That
    number was this install's corpus when the line was written; it read 140,293
    five days later, and a docstring that has to be re-measured to stay true is a
    claim with a shelf life. The property being declared does not depend on the
    count — it is whether a REPEATED invocation writes, spawns, or calls out.

    Every claim in `why` is EVIDENCE and cites a SYMBOL plus a quoted fragment
    rather than a line number, for the same reason: four other open PRs touch the
    guards cited here, and every line number in an earlier revision of this table
    had already drifted (one of them onto a comment about an unrelated cap) while
    the prose around it still read as verified.
    """

    safe: bool
    why: str
    # Printed WITH the rate rather than instead of it. A caveat has to travel
    # with the number, because the number is what gets pasted into a PR body.
    caveat: str = ""
    # The machine-checkable half: which constructs the prose above is standing
    # on. NOT enforced: `cites` defaults to `()` here and at
    # `not_replay_safe`, and `inline_blob` uses that unanchored form today — so
    # a guard CAN arrive with prose nothing checks. An earlier revision of this
    # comment claimed the constructor prevented it; it does not. `--list` prints
    # `cites: NONE` for such a guard, which is disclosure rather than
    # enforcement, and BLIND_SPOTS says so.
    #
    # There used to be an `evidence` field beside this one, carrying declared
    # side-effect FACTS that an AST walk re-derived. It is gone, with the walk:
    # deciding "this program has no side effects" by reading it is an open-set
    # claim, and four review rounds each found another spelling the reader
    # missed. `cites` survives because its claim is closed-set and checkable —
    # does this quoted fragment still occur in this named symbol — which is also
    # the claim that caught real rot (six citations went stale in five days).
    cites: tuple[Cite, ...] = ()


def not_replay_safe(
    why: str,
    *,
    cites: tuple[Cite, ...] = (),
    caveat: str = "",
) -> ReplaySafety:
    """Refuse a guard, with the evidence for the refusal. Refused guards stay in
    the table and still appear in --list: absence teaches nothing, and
    exclusion-by-absence is the pattern this replaced.

    This is the ONLY constructor now. Its sibling `replay_safe` returned
    `safe=True`, and the permission it granted rested on a purity claim no
    reader can establish — so both are gone, and every guard in the table is
    refused until #2036 supplies a mechanism (run the replay where the effects
    are impossible) in place of the claim.

    `caveat` survives because it describes how a replay WOULD have to be read,
    which is exactly the note #2036 needs and would otherwise be re-derived."""
    return ReplaySafety(safe=False, why=why, caveat=caveat, cites=cites)


_UNDECLARED = ReplaySafety(
    safe=False,
    why=(
        "no replay-safety declaration. Replaying a guard runs it against every "
        "command in this install's real history, so it is refused until someone "
        "states what that does to this machine: writes, subprocesses, network "
        "calls, and anything it DELEGATES to. Add safety=not_replay_safe(...) "
        "to its entry in GUARDS — that is the only declaration there is, "
        "because no guard is replayable pending #2036."
    ),
)


@dataclass(frozen=True)
class Guard:
    """One replayable guard.

    `shell` used to live in a separate `_SHELL_GUARDS` frozenset — two globals
    that could disagree about the same guard. One record per guard instead.
    """

    run: Callable[[str, str], bool]  # (command, cwd) -> blocked
    # NOT subprocess's shell=True. This means the guard is invoked by
    # SPAWNING A PROCESS per row rather than calling main() in-process,
    # which is what makes pool fan-out worth its cost. Named `shell` at
    # first; ruff S604 flagged every construction, and it was right that the
    # name reads as a security smell it is not.
    spawns_process: bool = False
    safety: ReplaySafety = _UNDECLARED  # DEFAULT REFUSED
    # Resolved ONCE in the parent, before any worker exists. Two reasons, and the
    # second is why it is a field rather than a call inside replay(): a resource
    # a guard needs must be fetched where a failure is still a clean exit rather
    # than a dead worker, and fork can only hand down what the parent already
    # has. Without it each worker resolved the resource itself, which made the
    # "the parent parses once and workers inherit it" claim below false.
    prepare: Callable[[], object] | None = None
    # The module _run_python_guard loads, or None for a shell guard. Its purpose
    # today is the LOADER: `_guard_bare_deps` walks this module's imports to
    # build the closure `_load_guard_from_this_checkout` refuses a foreign
    # checkout on. It used to also bind an evidence KIND to the mechanism; that
    # evidence is gone, and the binding went with it.
    #
    # Set it through `python_guard()` rather than by hand, so the module name is
    # written once and the runner cannot name a different module from the loader.
    py_module: str | None = None
    # The bare module names a SHELL guard hands work off to, which no Python
    # walk can reach: bash_safety has no module of its own and delegates through
    # a pipe. It lives on the Guard beside `py_module` because both say what the
    # guard RUNS — and it is load-bearing for the LOADER, not for any checker:
    # `_guard_bare_deps` widens the import closure with it, and that closure is
    # what `_load_guard_from_this_checkout` refuses a foreign checkout on. Drop
    # it and the refusal narrows silently.
    invokes: tuple[str, ...] = ()


def shell_guard(argv: Callable[[], list[str]], *, safety: ReplaySafety, **kw) -> Guard:
    """A guard invoked by spawning a shell, with argv resolved at call time.

    It used to take a second callable, `source_of`, and bind it to the shell
    EVIDENCE so a checker could confirm the artifact inspected was the artifact
    run. That binding is gone with the evidence — and it is worth recording why,
    because it read as sound: the identity check covered `source_of` and left
    `argv` free, so a guard whose argv wrote the operator's home directory while
    its source_of named the real blob verified CLEAN. Binding one of two inputs
    is not a binding.
    """
    return Guard(
        run=lambda c, w: _run_shell_guard(argv(), c, w),
        safety=safety,
        spawns_process=True,
        **kw,
    )


def python_guard(module: str, *, safety: ReplaySafety, **kw) -> Guard:
    """A guard that loads `module` in-process, with the name written ONCE.

    The runner used to be a lambda closing over the module name while nothing
    else recorded it, so no checker could tell which artifact a declaration was
    about — and adding a `py_module` field by hand would just create a second
    copy of the string to drift from the first. Here there is one.
    """
    return Guard(
        run=lambda c, w: _run_python_guard(module, c, w), py_module=module, safety=safety, **kw
    )


def _run_shell_guard(argv: list[str], cmd: str, cwd: str) -> bool:
    here = _effective_cwd(cwd)
    env = dict(os.environ)
    # The ONE variable measured to change a verdict rather than only a message.
    # bash_safety_hook.sh gates its `gh pr view` calls on
    #   [ "$_in_genesis" -eq 1 ] && [ "${GENESIS_CC_SESSION:-}" != "1" ] -> exit 0
    # so the same corpus yields one rate from an interactive session and another
    # from a dispatched one, which sets it to "1". A measurement tool whose
    # number depends on who ran it is not reporting a property of the guard.
    # Pinned ABSENT, and announced at startup, rather than silently inherited.
    #
    # Deliberately NOT a full allowlist. The obvious model is _child_env() in
    # tests/test_hooks/test_guard_ansic_fail_closed.py, and most of it is wrong
    # here: it pins HOME to a sandbox and sets GIT_CEILING_DIRECTORIES because a
    # TEST must not touch real state. This harness exists to measure THIS
    # install, so a sandbox HOME falsifies the number and a ceiling breaks the
    # recorded-cwd fidelity the corpus format was changed to get. Same reasoning,
    # opposite conclusion — stated so nobody "fixes" one to match the other.
    env.pop("GENESIS_CC_SESSION", None)
    # The shell's OWN startup channel, which is a different thing from a variable
    # the guard reads and is why the no-allowlist decision above does not cover
    # it. A non-interactive `bash -c` SOURCES $BASH_ENV before the command, and
    # this guard runs TWO bash processes per corpus row — the settings.json
    # command is itself a `bash -c '…'` string, which _run_shell_guard then wraps
    # in another (faithful to production, where the harness's outer shell stands
    # in for the one Claude Code uses to run the hook) — and spawns nested shells and command
    # substitutions inside each — so an operator whose environment exports
    # BASH_ENV would have their startup file executed hundreds of thousands of
    # times by a tool that claims to replay local history. SHELLOPTS/BASHOPTS are
    # the same channel by another door: exported, they turn options on in the
    # child (`errexit`, `xtrace`, `onecmd`) and change what the guard DOES, not
    # merely what it prints. Executing an operator's startup file is a side effect
    # of the HARNESS, never a property of this install being measured, so these
    # are pinned absent rather than inherited. ENV is included for the same reason
    # one level out: it is the POSIX-mode spelling, and the argv here is not
    # guaranteed to stay `bash` forever.
    for _startup in ("BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "BASH_XTRACEFD"):
        env.pop(_startup, None)
    proc = subprocess.run(  # noqa: S603 — fixed argv, no shell
        argv,
        input=json.dumps(_payload(cmd, here)),
        capture_output=True,
        text=True,
        timeout=_GUARD_TIMEOUT_S,
        cwd=here,
        env=env,
    )
    return proc.returncode == 2


#: One path, so the argv and the inspected source cannot name different files.
_BASH_SAFETY_HOOK = _REPO / "scripts" / "bash_safety_hook.sh"


@functools.cache
def _inline_blob() -> str:
    """The inline mega-guard, read from tracked settings.json.

    Located the same way tests/test_hooks/test_inline_settings_guard.py locates it,
    deliberately: if that discovery ever breaks, both break together and loudly,
    rather than this harness silently measuring a different hook.

    LAZY and memoised, not read at import. Eagerly, a reworded hook, a malformed
    settings.json, or a checkout where the blob moved made `import
    replay_guard_corpus` exit — taking down --list, whose entire job is
    EXPLAINING refusals, plus both in-process guards, replay() for library
    callers, and the whole test module. Five of six invocations never need this
    string; only one guard does, and now only that guard pays for it being
    absent. functools.cache keeps the single-parse property the eager read was
    hoisted out of the lambda to get (and with the fork pool, the parent parses
    once and workers inherit it).
    """
    data = json.loads((_REPO / ".claude" / "settings.json").read_text())
    for entries in data["hooks"].values():
        for entry in entries:
            for hook in entry.get("hooks", []):
                cmd = hook.get("command", "")
                if "git reset --hard" in cmd and "worktree" in cmd and "case " in cmd:
                    return cmd
    raise SystemExit("inline mega-guard not found in .claude/settings.json")


GUARDS: dict[str, Guard] = {
    "protected_paths": python_guard(
        "protected_paths_guard",
        safety=not_replay_safe(
            "REFUSED for the reason every guard is: replay permission is "
            "withheld until #2036 supplies a mechanism instead of a claim. What "
            "follows is the author's account of this guard, kept because #2036 "
            "will need it and because its citations are still checked — not "
            "because anything here established it. "
            "A pure argv/string classifier — no filesystem writes, no subprocess, "
            "no network. It DOES read the environment, which an earlier version "
            "of this line wrongly denied: protected_paths_guard._expand runs "
            "`os.path.expanduser(os.path.expandvars(token))` on each operand, "
            "main() expands again to spot a surviving `$` "
            '(`if "$" in os.path.expandvars(operand):`), and '
            "_legacy_substring_block / _protected_dirs / _protected_files each "
            'resolve `home = os.path.expanduser("~")`. Reads only — which the '
            "author took to establish replay safety, and nothing here does.",
            caveat=(
                "resolves ~ and $VARS while classifying, so a verdict depends on "
                "HOME and on whatever variables the command references. The "
                "recorded rows carry no environment, so the replay uses this "
                "session's — which is the honest choice for measuring THIS "
                "install, but it means an operand like $SOME_PATH is classified "
                "against today's value rather than the one it had when typed."
            ),
            cites=(
                Cite(
                    "protected_paths_guard",
                    "_expand",
                    "os.path.expanduser(os.path.expandvars(token))",
                ),
                Cite("protected_paths_guard", "main", 'if "$" in os.path.expandvars(operand):'),
                Cite(
                    "protected_paths_guard",
                    "_legacy_substring_block",
                    'home = os.path.expanduser("~")',
                ),
                Cite("protected_paths_guard", "_protected_dirs", 'home = os.path.expanduser("~")'),
                Cite("protected_paths_guard", "_protected_files", 'home = os.path.expanduser("~")'),
            ),
        ),
    ),
    "worktree_cwd": python_guard(
        "worktree_cwd_guard",
        safety=not_replay_safe(
            "REFUSED for the reason every guard is: replay permission is "
            "withheld until #2036 supplies a mechanism instead of a claim. What "
            "follows is the author's account of this guard, kept because #2036 "
            "will need it and because its citations are still checked — not "
            "because anything here established it. "
            "no writes, no network, no subprocess. It does scan /proc — "
            "worktree_cwd_guard._find_processes_in_dir runs "
            '`entries = os.listdir("/proc")` and '
            '`os.readlink(f"/proc/{pid}/cwd")` to list processes sitting in a '
            "target directory. It also reads sys.argv: main() branches on "
            '`if "--enter-worktree" in sys.argv:` (and the --exit-worktree '
            "sibling). That is a READ, which the author took to establish "
            "replay safety and nothing here does — and it is ambient "
            "process state, so _run_python_guard pins argv to this guard's "
            "production Bash-mode argv rather than inheriting the host's. Left "
            "inherited, an unrelated caller flag put every row through the "
            "Enter/ExitWorktree classifier instead.",
            caveat=(
                "reads /proc, so the DIAGNOSTIC TEXT varies between runs. The "
                "verdict does not: every branch after that read returns 2 "
                "(_block_with_pids and _block_no_direct_removal are both "
                "unconditional), so the rate is reproducible even though the "
                "message is not."
            ),
            cites=(
                Cite(
                    "worktree_cwd_guard", "_find_processes_in_dir", 'entries = os.listdir("/proc")'
                ),
                Cite(
                    "worktree_cwd_guard",
                    "_find_processes_in_dir",
                    'os.readlink(f"/proc/{pid}/cwd")',
                ),
                Cite("worktree_cwd_guard", "main", 'if "--enter-worktree" in sys.argv:'),
                # Empty fragment: the caveat's claim is that every branch after
                # the /proc read returns 2, which is an absence and not a
                # substring. Pinning the names is what a citation can honestly do.
                Cite("worktree_cwd_guard", "_block_with_pids", ""),
                Cite("worktree_cwd_guard", "_block_no_direct_removal", ""),
            ),
        ),
    ),
    "inline_blob": shell_guard(
        lambda: ["bash", "-c", _inline_blob()],
        prepare=_inline_blob,
        safety=not_replay_safe(
            "REFUSED for the reason every guard is: replay permission is "
            "withheld until #2036 supplies a mechanism instead of a claim. What "
            "follows is the author's account of this guard, kept because #2036 "
            "will need it and because its citations are still checked — not "
            "because anything here established it. "
            "a stdin->stderr classifier. Its only FILE redirect is >/dev/null; "
            "the rest are `>&2`, the diagnostic channel rather than a write. Its "
            "only nonzero exit is 2; the `stash` and `sqlite3` tokens in it are "
            "message text and a grep pattern, not invocations. RE-MEASURED "
            "2026-09-10 against the blob currently in .claude/settings.json "
            "(which changed since this line was first written): its only "
            "variable references are CMD and IN, its own shell locals — the blob "
            "itself reads no inherited environment variable. That is a claim "
            "about the BLOB, not about bash, and the difference is not academic: "
            "a non-interactive `bash -c` sources $BASH_ENV before running "
            "anything, and exported shell options change what the child DOES. "
            "MEASURED against this blob with the real payload for a "
            "recursive-force reset: clean, SHELLOPTS=onecmd and SHELLOPTS=errexit "
            "all give rc=2 (blocked), while SHELLOPTS=noexec gives rc=0 — the "
            "classifier goes inert and the harness scores the row as ALLOWED. So "
            "_run_shell_guard pins BASH_ENV/ENV/SHELLOPTS/BASHOPTS/BASH_XTRACEFD "
            "absent: without it, replaying this guard executes an operator's "
            "startup file twice per corpus row, and one exported option turns "
            "the whole measurement into a fail-open. It REFERENCES no other repo "
            "script, and the three program names in it — `git`, `sqlite3` and "
            "`systemctl`, the last inside the advice string "
            '`"Use: systemctl --user restart …"` — are '
            "both non-invocations: `git` appears inside the case pattern "
            '`*"git reset --hard"*` and in the advice text that follows it, and '
            '`sqlite3` inside the grep pattern `"sqlite3.*genesis\\.db"`. A '
            "pattern that MATCHES a command is not a command, and neither is a "
            "sentence telling the operator which one to run.",
        ),
    ),
    "bash_safety": shell_guard(
        lambda: ["bash", str(_BASH_SAFETY_HOOK)],
        # The three it actually RUNS, piped the raw command one after another.
        # MEASURED when the delegation scan first ran: the declaration named ONE
        # of them. They are here so the loader's import closure covers them.
        invokes=("destructive_command_guard", "protected_paths_guard", "git_discard_guard"),
        safety=not_replay_safe(
            "it DELEGATES to git_discard_guard.py — bash_safety_hook.sh pipes the "
            "raw command into it "
            '(`printf \'%s\' "$RAW" | "$_py" "$SCRIPT_DIR/hooks/'
            'git_discard_guard.py"`) on a git '
            "checkout/restore/reset/switch/clean/rm/mv/read-tree glob, and "
            "git_discard_guard._snapshot_worktree then runs git stash create "
            '(`["git", "-C", cwd, "stash", "create", "git-discard-guard '
            'snapshot"]` — quoted whole, because the elided form this line used '
            "to carry was a claim no checker could resolve) against the LIVE "
            "repository at each row's recorded directory. The objects that writes "
            "are not redirectable by any knob: _snapshot_dir's "
            '`resolve_store_dir("GENESIS_DISCARD_SNAPSHOT_DIR")` relocates the '
            "recovery RECORDS only, never the objects the stash puts in the "
            "target repo. MEASURED in a scratch repo with uncommitted work: 4 "
            "discard-shaped commands produced 4 recovery rows plus loose objects. "
            "A clean tree writes nothing, which is why an early probe found no "
            "problem. Secondary, and latent rather than live: bash_safety_hook.sh "
            "calls `gh pr view` (twice, for the PR number and its mergeable "
            "state), reachable when _in_genesis is 0 or when GENESIS_CC_SESSION "
            'is exactly "1" — the value every dispatched session sets. '
            "It delegates to TWO MORE guards, which no earlier revision of this "
            "line mentioned: the loop "
            "`for _guard in destructive_command_guard.py protected_paths_guard.py` "
            'pipes the same raw command into each ("$_py" "$SCRIPT_DIR/hooks/'
            '$_guard"). The author read both as pure argv/string classifiers '
            "that add no side effect "
            "to a replay, and the refusal above still rests entirely on "
            "git_discard_guard. Recorded anyway, because the reason this guard's "
            "declaration was wrong twice is that it reasoned about the script and "
            "not about what the script runs. The remaining three guard names in "
            "the file are not invocations: git_push_guard.py appears only in an "
            "`[ -f ... ]` existence test used to detect a genesis checkout, and "
            "shell_parse.py and worktree_cwd_guard.py only in comments. The "
            "delegates run through `python3` — `_py=$(command -v python3 …)`, "
            "which no earlier revision of this line mentioned either — so a "
            "replay pays a process spawn per matching row on top of the guard's "
            "own work. `rm` and `mv` occur as the SUBCOMMAND names in the "
            "`*git*rm*|*git*mv*` case glob and in comments about what the guard "
            "matches; neither is invoked. AND IT IS NOT WIRED BY THIS REPO, which "
            "the table above obscures by listing it beside five guards that are. "
            "`bash_safety_hook.sh` does not appear in this repo's "
            "`.claude/settings.json`, and MEASURED across every ref it never has: "
            "`git log --all -S'bash_safety_hook.sh' -- .claude/settings.json` "
            "returns nothing, no install script provisions it, and the CHANGELOG "
            "records the absence as the reason a mergeable check was moved out of "
            "this script and into git_push_guard.py (#290). Where it runs at all it "
            "is registered by hand in a USER-level settings file outside this repo. "
            "Two consequences the other five do not carry: on a fresh clone this "
            "guard is not wired, so a rate measured for it here would be the rate "
            "of a hook nothing runs; and its REGISTRATION — the wall clock the "
            "shared parser's cost bounds are calibrated against — is install-"
            "specific and cannot be established from inside this repo at all.",
            cites=(
                Cite(
                    "scripts/bash_safety_hook.sh",
                    None,
                    'printf \'%s\' "$RAW" | "$_py" "$SCRIPT_DIR/hooks/git_discard_guard.py"',
                ),
                Cite(
                    "scripts/bash_safety_hook.sh",
                    None,
                    "for _guard in destructive_command_guard.py protected_paths_guard.py; do",
                ),
                Cite(
                    "git_discard_guard",
                    "_snapshot_worktree",
                    '["git", "-C", cwd, "stash", "create", "git-discard-guard snapshot"]',
                ),
                Cite(
                    "git_discard_guard",
                    "_snapshot_dir",
                    'resolve_store_dir("GENESIS_DISCARD_SNAPSHOT_DIR")',
                ),
            ),
        ),
    ),
    "git_discard": python_guard(
        "git_discard_guard",
        safety=not_replay_safe(
            "PRESENT AND REFUSED rather than absent, because absence teaches "
            "nothing at --list and absence-as-exclusion is the pattern that "
            "already failed here. `git stash create` per candidate command "
            "writes objects into whatever live repository the row was recorded "
            "in, and each snapshot writes a recovery record into the store "
            "git_discard_guard._snapshot_dir resolves. That store is bounded — "
            "one file per hook flush, size-trimmed by disk_hygiene.sh's "
            "prune_hook_audit_logs step, oldest whole files dropped — so one "
            "replay would evict the genuine recovery history it exists to hold. "
            "(An earlier revision of this line described a single JSONL "
            "self-trimming at 1 MB. That was true when written and #1609 replaced "
            "it; the conclusion is unchanged, the mechanism is not.) "
            "It is also the one guard not wrapped by run_guard, so this harness's "
            "crash-counts-as-block rule would misreport it: in production it "
            "fails OPEN.",
            cites=(
                Cite(
                    "git_discard_guard",
                    "_snapshot_worktree",
                    '["git", "-C", cwd, "stash", "create", "git-discard-guard snapshot"]',
                ),
                Cite(
                    "git_discard_guard",
                    "_snapshot_dir",
                    'resolve_store_dir("GENESIS_DISCARD_SNAPSHOT_DIR")',
                ),
                # run_guard is cited by NAME only. The claim is that this guard is
                # not wrapped by it — an absence, which no substring of anything
                # can establish. What the citation pins is that the wrapper still
                # exists under that name, so the sentence keeps a live referent.
                Cite("hook_input", "run_guard", ""),
            ),
        ),
    ),
    "git_push": python_guard(
        "git_push_guard",
        safety=not_replay_safe(
            "NOT read-only, and an earlier revision of this line said it was. It "
            "shells out to `gh repo view` / "
            "`gh pr view` and to git at classify time, and a large fraction of "
            "the corpus is exactly the shape that reaches those calls. MEASURED "
            "on this install 2026-09-10: 2,371 push-shaped rows and 2,587 "
            "`gh pr create|merge`-shaped ones out of 140,293 (3.5%). That is "
            "thousands of live GitHub API calls against the owner's account, and "
            "their rate limit, from a tool whose docstring says it replays local "
            'history. "Read-only" and "safe to run thousands of times against a '
            'remote API" are different claims, and the count only grows: the '
            "same three figures read 1,195 / 924 / 51,052 five days earlier. "
            "There is a stronger objection than the call volume, and no earlier "
            "revision of this line recorded it: this guard WRITES on its "
            "decision path. `push_allowlist.record(urls, cur)` runs before the "
            "verdict is set, into the same store that "
            "`push_allowlist.is_recorded(urls, cur)` consulted earlier in the "
            "same function — so replaying row N changes how row N+k is "
            "classified, and the run corrupts the operator's real allowlist "
            "while doing it. That order-dependence survives any sandbox which "
            "leaves the store writable, so this guard is refused on its own "
            "merits and not only by the standing policy.",
            cites=(
                # `spawns` is the fact this refusal rests on, so it gets the cites
                # that fail if the shelling-out moves. writes_fs arrives
                # transitively through audit_jsonl, the override-record store.
                Cite("git_push_guard", "_current_branch", "subprocess.run"),
                Cite("git_push_guard", "_derive_repo_from_cwd", "subprocess.run"),
            ),
        ),
    ),
}

# ── verifying the declarations ────────────────────────────────────────────────
#
# This lives in the SCRIPT, not in the test, and that is the whole point of it.
# It began in the test file, and four of the six findings on the first external
# review were the same consequence: "these declarations are checked" was true
# only while CI happened to run one test module, while this file, `--list` and
# the PR body all said it unconditionally. A developer who edited a guard and
# replayed before CI got no protection at all — which is exactly the moment a
# declaration is most likely to be stale.
#
# So `main()` runs `verify_declarations()` on both paths and REFUSES on failure.
# There is deliberately no --force, for the same reason the refusal default has
# none: an override on a measurement tool is a bypass.


def _import_closure(module: str, hooks: Path) -> list[str]:
    """Every module reachable from `module` whose name resolves under `hooks`.

    Bounded to that directory on purpose — the same boundary `_guard_bare_deps`
    derives — so the walk terminates and never wanders into the stdlib.
    Transitive is what reaches `audit_jsonl`, two hops out from git_discard and
    git_push, writing files and reading argv where no declaration named it.
    """
    if not (hooks / f"{module}.py").is_file():
        # NOT the same as "the closure is empty". A missing ROOT means the checker
        # could not look at all, and an all-False declaration about a deleted
        # artifact would otherwise sail through five empty fact sets. Imports that
        # resolve OUTSIDE hooks/ are still ignored, which is the intended bound.
        raise DeclarationError(
            f"evidence names {module!r}, which does not resolve under {hooks}. "
            "The module was renamed or deleted and the declaration still describes "
            "it — nothing was checked."
        )
    seen: set[str] = set()
    stack = [module]
    order: list[str] = []
    while stack:
        name = stack.pop()
        path = hooks / f"{name}.py"
        if name in seen or not path.is_file():
            continue
        seen.add(name)
        order.append(name)
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if isinstance(node, ast.Import):
                stack.extend(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                stack.append(node.module.split(".")[0])
    return sorted(order)


def _executable_source(src: str, path: Path) -> str:
    """`src` with comments and docstrings removed, for citation matching.

    A citation is supposed to anchor BEHAVIOUR. Matching the raw text lets a
    fragment survive in a comment after the implementation it described is gone —
    the citation stays green while the thing it vouches for has been deleted,
    which is precisely the rot this record exists to catch, one level in.

    Python is tokenized, so a `#` inside a string literal is safe. A shell file
    has no tokenizer here and gets FULL-LINE comments stripped only; a trailing
    `# …` on a command line is left in place rather than guessed at, because
    deciding whether a `#` starts a comment is shell parsing and this file does
    not do shell parsing. Stated rather than silently partial.
    """
    if path.suffix != ".py":
        return "\n".join(line for line in src.splitlines() if not line.lstrip().startswith("#"))
    try:
        tree = ast.parse(src, str(path))
    except SyntaxError as exc:
        # LOUD. Returning `src` here handed back comment-INCLUSIVE text from a
        # function contracted to strip comments, silently — so a fragment
        # surviving only in a comment resolved and the citation stayed green.
        raise DeclarationError(f"cannot parse {path} to strip comments: {exc}") from exc
    # Docstrings are ordinary Expr/Constant statements. Blank the STRING'S SPAN,
    # not its physical lines: a docstring may share a line with executable code
    # (`"…"; subprocess.run(...)` is valid), and blanking whole lines destroyed
    # that code — so a still-valid citation was reported stale, and because
    # verify_declarations() gates every CLI path, ONE citation of that shape made
    # the tool refuse every mode. A false refusal is the expensive direction.
    #
    # Spaces rather than deletion, and sliced on BYTES: ast column offsets are
    # UTF-8 byte offsets, and this file is full of non-ASCII prose, so slicing
    # the str would mis-cut. Equal-length replacement also keeps every later
    # offset on the same line valid.
    raw = [line.encode() for line in src.splitlines()]
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list) or not body:
            continue
        first = body[0]
        if not (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
            and first.end_lineno is not None
            and first.end_col_offset is not None
        ):
            continue
        for n in range(first.lineno, first.end_lineno + 1):
            line = raw[n - 1]
            start = first.col_offset if n == first.lineno else 0
            end = first.end_col_offset if n == first.end_lineno else len(line)
            raw[n - 1] = line[:start] + b" " * (end - start) + line[end:]
    stripped = "\n".join(line.decode() for line in raw)
    try:
        toks = tokenize.generate_tokens(io.StringIO(stripped).readline)
        out_lines = stripped.splitlines()
        for tok in toks:
            if tok.type == tokenize.COMMENT:
                row, col = tok.start
                out_lines[row - 1] = out_lines[row - 1][:col]
        return "\n".join(out_lines)
    except (tokenize.TokenError, IndentationError) as exc:
        raise DeclarationError(
            f"cannot tokenize the cited region of {path} to strip comments: {exc}"
        ) from exc


def cite_source(cite: Cite, hooks: Path | None = None) -> tuple[str, str]:
    """(executable haystack, where) for one citation, or raise naming the miss."""
    hooks = hooks or _HOOKS
    # A "/" means a repo-relative path (a shell script); a bare name is a module
    # under scripts/hooks/, resolved exactly the way the harness resolves guards,
    # so a citation cannot point somewhere the loader would not go.
    path = _REPO / cite.module if "/" in cite.module else hooks / f"{cite.module}.py"
    if not path.is_file():
        raise DeclarationError(f"cited file no longer exists: {cite.module}")
    src = path.read_text()
    if cite.symbol is None:
        return _executable_source(src, path), cite.module

    matches = [
        node
        for node in ast.walk(ast.parse(src, str(path)))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        and node.name == cite.symbol
    ]
    if not matches:
        raise DeclarationError(
            f"cited symbol {cite.module}.{cite.symbol} no longer exists — it was "
            "renamed, moved, or deleted, and the declaration still leans on it"
        )
    # REFUSE rather than take the first. `ast.walk` is breadth-first, so among a
    # method and a module function of the same name — or an ImportError fallback
    # pair — it returns whichever is shallower, which for a redefinition is the
    # DEAD one. A citation silently resolving against unreachable code is worse
    # than one that fails.
    if len(matches) != 1:
        raise DeclarationError(
            f"{cite.module}.{cite.symbol} is defined {len(matches)}x in that file, "
            "so a citation naming only the symbol cannot say which one it means. "
            "Cite a fragment unique to the definition you mean, or rename one."
        )
    node = matches[0]
    segment = ast.get_source_segment(src, node)
    if segment is None:
        raise DeclarationError(f"could not read source for {cite.module}.{cite.symbol}")
    # get_source_segment EXCLUDES decorators, so a fragment living in
    # `@functools.cache` would report "no longer there" — a true failure with a
    # false cause. Prepend them.
    if node.decorator_list:
        # DEDENT. `get_source_segment` starts the `def` at column 0 while the
        # decorator lines keep their class indentation, so a decorated METHOD
        # produced a mixed-indent segment that raised IndentationError and fell
        # back to raw source. The shipped test used a module-level function, the
        # one shape where this works.
        # Dedent the DECORATOR lines only. `get_source_segment` already returns
        # the `def` at column 0 with its body relative to that, so dedenting the
        # concatenation is a no-op (the common prefix is "" because of the def)
        # and leaves an indented decorator above an unindented def — which is
        # itself an IndentationError, i.e. the bug wearing a different hat.
        first = min(d.lineno for d in node.decorator_list)
        decorators = textwrap.dedent("\n".join(src.splitlines()[first - 1 : node.lineno - 1]))
        segment = decorators + "\n" + segment
    return _executable_source(segment, path), f"{cite.module}.{cite.symbol}"


#: What this checker CANNOT see, printed by --list and carried in one place so
#: the prose and the list cannot disagree. An earlier revision said "the three
#: blind spots that remain" — a COUNT, which is falsifiable in a way "some"
#: is not, and it was already wrong when written.
BLIND_SPOTS: tuple[str, ...] = (
    "NOTHING here establishes that a guard is safe to replay. This tool checks "
    "that the prose in a declaration still points at code that exists; it makes "
    "no claim about what that code DOES. Every guard is refused for replay, and "
    "issue #2036 is where the permission comes back — by running the replay "
    "where the effects are impossible, rather than by reading the guard harder.",
    "A citation is checked as TEXT. `cite_source` resolves the module and the "
    "symbol and asserts the fragment occurs in that symbol's source. What it "
    "cannot tell you is whether the fragment still MEANS what the prose around "
    "it says — only that it is still there.",
    "Comment-stripping before that match is COMPLETE FOR PYTHON ONLY, which is "
    "tokenized. A non-Python file gets FULL-LINE comments removed and nothing "
    "else, because deciding whether a `#` starts a comment is shell parsing and "
    "this tool does not parse shell. So a fragment cited from a shell file can "
    "still match from inside a TRAILING comment — the exact rot the check exists "
    "to catch — and 2 of the 19 citations here are shell.",
    "A citation with no SYMBOL matches anywhere in the whole file, unscoped: it "
    "says the text is present somewhere, not that it is present in the "
    "construct the prose is about. Both shell citations are of this kind.",
    "A citation with an EMPTY fragment asserts only that the symbol exists — "
    "deliberately, for a claim about absence that no substring can carry, but it "
    "is a weaker check than the others and 3 of 19 are like this.",
    "A declaration with NO citations is checked by nothing. The prose is then "
    "exactly as trustworthy as the person who wrote it, which is the state this "
    "whole record was built to get away from — and `inline_blob` is in exactly "
    "that state today.",
    "Verification and execution are two reads of the same files, separated by "
    "the corpus build. Nothing re-checks between them. This is dormant while no "
    "guard is replayable, and becomes live again the moment one is.",
    "A previous revision also walked each guard's imports and declared whether "
    "it writes, spawns or calls out. That is gone. Deciding it by reading is an "
    "open-set problem — aliases, getattr, shell redirections, dotted package "
    "imports — and across four review rounds each fix surfaced another spelling "
    "the previous reader had missed, including three fail-opens inside the "
    "checks themselves. The absence of those facts here is deliberate, and is "
    "not an invitation to reinstate them.",
)


def verify_declarations(hooks: Path | None = None) -> list[str]:
    """Every declaration in GUARDS, re-derived from source. Empty list = clean.

    ONE check: every CITATION still resolves, against executable source. There
    were five. The other four asked whether a guard writes, spawns or calls out,
    and answered by reading it — an open-set question that four review rounds
    could not close, so they are gone along with the replay permission they
    granted. A guard with no citations is therefore checked by NOTHING, which is
    stated in BLIND_SPOTS rather than left for a reader to notice.

    THREE outcomes per guard, not two. A declaration that could not be checked —
    a cited module that does not resolve, a file that will not parse — is a
    PROBLEM, never silence, and it arrives as a problem string rather than as a
    traceback: an escaping exception used to take `--list` down with it, and
    explaining refusals is the one thing `--list` exists to do.
    """
    hooks = hooks or _HOOKS
    problems: list[str] = []
    for name, guard in sorted(GUARDS.items()):
        try:
            problems += _verify_one(name, guard, hooks)
        except (DeclarationError, OSError, SyntaxError, UnicodeDecodeError, SystemExit) as exc:
            problems.append(
                f"{name}: COULD NOT CHECK this declaration — {exc}. That is not a "
                "pass; nothing was verified. Fix the cause, or the guard stays refused."
            )
    return problems


def _verify_one(name: str, guard: Guard, hooks: Path) -> list[str]:
    """One guard's citations, re-resolved against source.

    This used to dispatch a fact walk and a shell scan as well, and the
    difference between what it checks now and what it checked then is the
    difference between a closed-set claim and an open-set one. "This quoted
    fragment still occurs in this named symbol" has a finite answer the code can
    compute. "This program has no side effects" does not, and four review rounds
    each found another spelling of the effect the previous round's reader had
    missed.

    Kept per-guard, and still called inside a per-guard `try`, so a module that
    cannot be read at all is COULD-NOT-CHECK for THAT guard rather than an abort
    for the whole run — `--list` exists to explain refusals, and a checker crash
    used to take it down with it.
    """
    problems: list[str] = []

    for cite in guard.safety.cites:
        try:
            haystack, where = cite_source(cite, hooks)
        except DeclarationError as exc:
            problems.append(f"{name}: {exc}")
            continue
        # An empty fragment is a deliberate symbol-existence citation; getting
        # here already proved the symbol resolves, and `"" in x` would be the
        # vacuous assertion this file bans elsewhere.
        if cite.fragment and cite.fragment not in haystack:
            problems.append(
                f"{name}: the fragment cited from {where} is no longer in its "
                f"EXECUTABLE source —\n    {cite.fragment!r}\n"
                "  It was edited, reflowed, moved to another symbol, or is now "
                "only present in a comment. Re-read the source and restate the "
                "evidence; do NOT relax the fragment until it matches, which "
                "keeps the citation green while the claim it supports has "
                "quietly changed."
            )
    return problems


class Result(NamedTuple):
    """One guard's replay. `valid` is False when anything crashed or timed out —
    the rate is still printed, because seeing it is how you diagnose the cause,
    but the process must not exit 0 on it."""

    blocked: int
    valid: bool


class Outcome(NamedTuple):
    """One command's result. A NamedTuple because it crosses the mp.Pool
    boundary and pickles as a plain tuple, and because four positional bools
    were already one transposition away from a silent mis-count."""

    blocked: bool
    substituted: bool
    crashed: bool
    timed_out: bool
    # The row this outcome is ABOUT, carried rather than re-derived. The pooled
    # path used to recover it as `corpus[i - 1]`, which is correct only because
    # `imap` preserves order — so a future switch to `imap_unordered` for speed
    # would silently attribute every printed sample to the wrong command, and
    # the samples are exactly what a human reads to turn a rate into a verdict.
    # It already crosses the pickle boundary; carrying two more strings costs
    # nothing and removes the ordering dependency entirely.
    row: tuple[str, str]


def _probe(args: tuple[str, str, str]) -> Outcome:
    """One command's outcome, with the reasons kept SEPARATE from the verdict.

    Crashes and timeouts both count as blocks — that is what production does for
    these fail-closed guards — but each is reported on its own channel. Folding
    them into the numerator silently is how a guard that never ran once printed a
    clean, quotable 100%.
    """
    guard, cmd, cwd = args
    row = (cmd, cwd)
    _SUBSTITUTED_CWD["n"] = 0
    try:
        hit = bool(GUARDS[guard].run(cmd, cwd))
        return Outcome(hit, bool(_SUBSTITUTED_CWD["n"]), False, False, row)
    except subprocess.TimeoutExpired:
        # A hung guard is not a pass. It was already counted as a block, but
        # invisibly: crashed stayed False, so nothing in the report distinguished
        # "the guard blocked this" from "the guard never answered". A hang and a
        # crash also have different fixes, which is why they get different verbs.
        return Outcome(True, bool(_SUBSTITUTED_CWD["n"]), False, True, row)
    except KeyboardInterrupt:
        # The one BaseException that must still propagate: swallowing it would
        # make Ctrl-C during a multi-minute sweep do nothing visible.
        raise
    except BaseException:
        # BaseException, not Exception, and the difference is a HANG rather than
        # a mis-count. `SystemExit` is a BaseException, so it escapes an
        # `except Exception` here, escapes multiprocessing.pool.worker's own
        # `except Exception`, and kills the worker WITHOUT delivering a result —
        # the parent then blocks forever in imap's next(). MEASURED: with a
        # settings.json carrying no inline blob, `--guard inline_blob --jobs 4`
        # hung indefinitely (killed at 25s) while `--jobs 1` exited cleanly, so
        # the behaviour also depended on the host's core count.
        #
        # A guard is allowed to exit rather than return — `run_guard` is built
        # around exactly that — so this is a property of the guard contract, not
        # of one guard. Every non-interrupt exit becomes a disclosed crash, which
        # is what the serial path already did.
        return Outcome(True, bool(_SUBSTITUTED_CWD["n"]), True, False, row)


def replay(guard: str, corpus: list[tuple[str, str]], jobs: int) -> Result:
    """Replay the corpus through one guard.

    The two guard shapes have different costs, so they get different strategies.
    Figures are PER ROW, because the corpus size is not stable — MEASURED on this
    install 2026-09-10 over 140,293 rows:

      * in-process Python guard  ~0.14 ms/row  (protected_paths: 20 s total)
      * subprocess shell guard   ~6 ms/row wall at 6 workers (inline_blob:
        2,000 rows in 12 s, so the full corpus projects to ~14 min)

    So shell guards fan out across processes and Python guards stay serial: the
    Python ones are already fast, and they hold module state a pool would have to
    re-import per worker.

    An earlier revision put the shell cost at ~260 ms/row and the serial total at
    ~3.5 h. That conflated the two shell guards: the 260 ms belongs to
    `bash_safety`, which shells out to git per invocation — and `bash_safety` is
    declared NOT replay-safe and never runs. The only shell guard that reaches
    this path is a pure string classifier that spawns bash and nothing else,
    which is ~40x cheaper. Quoting the expensive guard's cost for the cheap one
    made the tool look unusable at full corpus size when it is not.
    """
    # Second layer. The CLI refuses before it gets here, but importing this
    # module and calling replay() directly must not be a way around the
    # declaration — a bypass that needs no flag is still a bypass.
    safety = GUARDS[guard].safety
    if not safety.safe:
        raise RuntimeError(f"{guard} is not replay-safe: {safety.why}")

    # BEFORE the fan-out, and before the first row. A guard that resolves a
    # resource lazily must do it here or every worker repeats the work — and if
    # resolving RAISES, doing it in the parent turns what was an undelivered
    # result and an indefinitely blocked imap into an ordinary exception.
    if GUARDS[guard].prepare is not None:
        GUARDS[guard].prepare()

    blocked: list[tuple[str, str]] = []
    substituted = 0
    crashed = 0
    timed_out = 0
    # BOTH paths go through _probe, so they cannot drift in what they count. They
    # did: the pool swallowed every exception as a block while the serial loop
    # let it propagate, so the same broken guard reported 100% blocked or a
    # traceback depending only on the job count.
    if GUARDS[guard].spawns_process and jobs > 1:
        import multiprocessing as mp

        # fork EXPLICITLY, not the platform default. `_probe` resolves the guard
        # out of the module-global GUARDS table, so a spawn/forkserver worker —
        # which re-imports this module rather than inheriting it — loses any
        # entry a caller registered at runtime, and re-does whatever `prepare`
        # already resolved. fork inherits both copy-on-write instead.
        #
        # (An earlier version of this comment justified the choice with
        # `_INLINE_BLOB`, a module-level constant that no longer exists, and
        # claimed the parent parses settings.json once. Neither was true after
        # the read became lazy: the parent never invoked the guard, so every
        # worker parsed it. `prepare` is what makes the single-parse claim true,
        # rather than deleting the claim.)
        #
        # Python 3.14 makes forkserver the Linux default while `requires-python`
        # here is >=3.12, so leaving it implicit means the tool behaves
        # differently on two supported interpreters. get_context("fork") is the
        # documented way to say a program needs fork; the DeprecationWarning that
        # accompanies it fires only for MULTI-THREADED parents, and this is a
        # single-threaded CLI.
        ctx = mp.get_context("fork")
        with ctx.Pool(jobs) as pool:
            results = pool.imap(_probe, ((guard, c, w) for c, w in corpus), chunksize=32)
            for i, outcome in enumerate(results, 1):
                if i % 2000 == 0:
                    print(f"  … {i}/{len(corpus)}", file=sys.stderr)
                substituted += outcome.substituted
                crashed += outcome.crashed
                timed_out += outcome.timed_out
                if outcome.blocked:
                    blocked.append(outcome.row)
    else:
        for i, (cmd, cwd) in enumerate(corpus, 1):
            if i % 5000 == 0:
                print(f"  … {i}/{len(corpus)}", file=sys.stderr)
            outcome = _probe((guard, cmd, cwd))
            substituted += outcome.substituted
            crashed += outcome.crashed
            timed_out += outcome.timed_out
            if outcome.blocked:
                blocked.append(outcome.row)
    n = len(corpus)
    pct = (100.0 * len(blocked) / n) if n else 0.0
    # "blocked", not "benign". Nothing here classifies a command as benign or
    # dangerous, and the earlier wording asserted the classification anyway —
    # directly against this script's promise to report a rate and never a
    # verdict. It matters: the figure it produced was quoted in a PR body as a
    # false-positive rate when this PR's own numbers said 146 of 150 were
    # genuine. Reading the sample below is how a rate becomes a verdict.
    print(f"{guard:16s} blocked {len(blocked)}/{n} ({pct:.2f}%) — UNCLASSIFIED")
    if safety.caveat:
        # With the rate, not in --list only. The number is what gets pasted into
        # a PR body, so anything qualifying it has to travel alongside it.
        print(f"    caveat: {safety.caveat}")
    # NO SAMPLE OUTPUT. `--show` printed the first N blocked commands, and it is
    # LIFTED OUT of this PR rather than patched, because two independent review
    # findings landed on those nine lines and both were about the same thing: the
    # printed sample not being what was actually measured.
    #
    #   * it promised VERBATIM and delivered `" ".join(cmd.split())[:150]`, which
    #     collapses significant whitespace and drops the tail — possibly the very
    #     token that caused the block;
    #   * it labelled the row with the RECORDED cwd while `_effective_cwd()` had
    #     classified it from the repo root, and 27% of rows are substituted, so a
    #     reader could attribute a cwd-dependent verdict to a directory that was
    #     never used.
    #
    # Both are fixable, neither is fixable in nine lines, and the surface prints
    # real command lines that demonstrably contain secrets passed in argv — so it
    # gets its own change with its own review rather than riding along here — see
    # issue #2007, which records what a correct version owes. The
    # blocked ROWS are still accumulated (that is where the count comes from, and
    # it is what a differential mode would diff); only the printing is gone.
    if substituted:
        print(
            f"    note: {substituted}/{n} replayed from the repo root because the "
            "recorded directory no longer exists",
        )
    if crashed:
        # Loud, and phrased so the number above cannot be quoted as a rate. A
        # crash counted as a block is how a guard that never ran once prints a
        # clean 100%.
        print(
            f"    WARNING: {crashed}/{n} invocations RAISED and were counted as "
            "blocks — the figure above is not a measurement until this is 0"
        )
    if timed_out:
        print(
            f"    WARNING: {timed_out}/{n} invocations TIMED OUT after "
            f"{_GUARD_TIMEOUT_S}s and were counted as blocks — production would "
            "block too, but a hung guard is not the same measurement as a "
            "deliberate one"
        )
    # The COUNT is not the whole result. A guard that crashed or hung on every
    # row still produces a number, and main() used to discard this value and
    # return 0 — so a wrapper saw success while the output said, in words, that
    # the figure is not a measurement. Refusals already exit 2 for exactly that
    # reason; this closes the same hole one level in.
    return Result(blocked=len(blocked), valid=not crashed and not timed_out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    # MUTUALLY EXCLUSIVE, because every pairing of these silently produced a
    # SUCCESSFUL PARTIAL RUN rather than an error. `--all --guard <name>` ran
    # that one guard and exited 0 while the closing `NOT MEASURED` line named
    # only the REFUSED guards — so the other replayable ones were omitted from
    # both the run and the disclosure, which is the one thing that line exists to
    # prevent. `--list` combined with either simply won and exited 0 without
    # measuring anything. A selector conflict is a question the tool cannot
    # answer, and answering it with a subset is worse than refusing.
    mode = ap.add_mutually_exclusive_group()
    # Refused guards stay in `choices` deliberately. Dropping them would answer
    # `--guard bash_safety` with "invalid choice", which reads as a typo; the
    # useful answer is the paragraph saying what replaying it would do.
    mode.add_argument("--guard", choices=sorted(GUARDS))
    mode.add_argument("--all", action="store_true")
    mode.add_argument("--list", action="store_true")
    ap.add_argument("--rebuild", action="store_true", help="re-extract the corpus")
    ap.add_argument(
        "--limit",
        type=int,
        default=None,
        help="cap corpus size (smoke runs); omit for the whole corpus",
    )
    ap.add_argument(
        "--jobs",
        type=int,
        default=max(1, (os.cpu_count() or 2) - 2),
        help="parallel workers for the subprocess-based shell guards "
        "(leaves 2 cores for the live services on this box)",
    )
    args = ap.parse_args()

    if args.limit is not None and args.limit < 1:
        # `--limit 0` used to mean NO LIMIT, because 0 is falsy and the slice was
        # guarded by `if args.limit`. Meanwhile `--show 0` means "show none". An
        # operator smoke-testing the empty-corpus refusal with `--limit 0` got
        # the full multi-minute run instead, with no message. The default is None
        # now, so "omitted" and "zero" are different things and zero is refused
        # rather than silently reinterpreted.
        ap.error("--limit must be >= 1 (omit it entirely to use the whole corpus)")
    if args.jobs < 1:
        # The same guard --show and --limit already have, and it was the missing
        # one. `jobs > 1` is the pool test, so 0 or a negative silently takes the
        # SERIAL path — turning a ~14-minute pooled run into hours with no
        # message at all. A wrong number is loud here; a wrong runtime is not.
        ap.error("--jobs must be >= 1")

    # BEFORE anything else on every path. The declarations decide whether a
    # guard may be run against this install's entire command history, so a stale
    # one is most dangerous exactly when someone has just edited a guard and is
    # reaching for this tool. Verifying only in CI left that window open.
    problems = verify_declarations()
    if problems:
        print(
            "REFUSED: the replay-safety declarations do not match the source.\n",
            file=sys.stderr,
        )
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        print(
            "\nThere is deliberately no --force. A declaration is what permits a "
            "guard to run against every command on this box; an override on it is "
            "a bypass, not a convenience. Fix the declaration or the code.",
            file=sys.stderr,
        )
        return 2

    if args.list:
        if args.rebuild:
            # --list returns before load_corpus, so --rebuild here does nothing.
            # Say so: the only thing worse than ignoring a flag is ignoring it
            # quietly, and an operator who passed it is waiting for a rebuild.
            print(
                "note: --rebuild has no effect with --list (nothing reads the "
                "corpus on this path); run `--rebuild` on its own to rebuild "
                "the cache. It used to say 'run it with --guard or --all', "
                "which now always refuse.",
                file=sys.stderr,
            )
        # Every guard, INCLUDING the refused ones. A refused guard vanishing from
        # --list is exactly the absence-as-exclusion pattern this replaced.
        for name in sorted(GUARDS):
            safety = GUARDS[name].safety
            print(f"{name:16s} {'replayable' if safety.safe else 'REFUSED'}")
            print(f"    {safety.why}")
            if safety.caveat:
                print(f"    caveat: {safety.caveat}")
            if guard_invokes := GUARDS[name].invokes:
                print(f"    delegates to: {', '.join(guard_invokes)}")
            if safety.cites:
                print(f"    cites: {len(safety.cites)} construct(s), machine-resolved")
            else:
                # The weakest row in the table, and it used to look exactly like
                # the checked ones: absent output reads as nothing-to-say rather
                # than nothing-checked. Say it where the operator is looking.
                print("    cites: NONE — nothing in the prose above is machine-checked")
        print("\nNot covered, and named rather than left silent:")
        for spot in BLIND_SPOTS:
            print(f"  - {spot}")
        return 0
    if args.rebuild and not args.guard and not args.all:
        # `--rebuild` ALONE rebuilds the cache and stops. It has to be reachable
        # on its own now: with every guard refused, `--guard` and `--all` return
        # before load_corpus(), so the only two paths that used to build the
        # corpus can no longer reach it — and this tool's own help promised the
        # corpus build still worked. Advertising an operation no code path can
        # perform is the failure this file exists to stop doing.
        rows = load_corpus(rebuild=True)
        # stderr, matching its sibling below: the absolute cache path embeds the
        # operator's home directory, and stdout is the surface this tool's output
        # gets pasted from. Pre-existing, fixed here because it is the same
        # invariant the new provenance line asserts, in the same file — leaving
        # it would ship a contradiction of this change's own rule.
        if getattr(rows, "incomplete", False):
            print(
                f"corpus rebuild incomplete: {len(rows)} rows extracted but NOT "
                f"cached as complete ({_skip_summary(rows.skipped_files, rows.skipped_dirs)}) "
                f"-> {_CACHE}",
                file=sys.stderr,
            )
            # Nonzero, like every other refusal in this function: with no
            # previous cache this run published nothing, and a status-only
            # caller must not read exit 0 as "the cache was rebuilt".
            return 2
        print(f"corpus rebuilt: {len(rows)} rows -> {_CACHE}", file=sys.stderr)
        return 0
    if not args.guard and not args.all:
        ap.error("pass --guard <name>, --all, --list, or --rebuild")

    # Refuse BEFORE load_corpus: the corpus build walks the whole transcript
    # tree, and a refusal
    # that arrives after it has already spent the time is not a refusal.
    if args.guard and not GUARDS[args.guard].safety.safe:
        print(f"REFUSED: {args.guard} is not replay-safe.\n", file=sys.stderr)
        print(f"  {GUARDS[args.guard].safety.why}\n", file=sys.stderr)
        print(
            "  There is deliberately no --force. An override on a measurement "
            "tool is a bypass, and bypasses do not stay confined to the tool "
            "that adds them.\n\n"
            "  Nor is there a guard you can fix to get past this: NO guard is "
            "replayable. The checks that would establish it were deleted for "
            "deciding an open-set question by reading, and issue #2036 restores "
            "replay by confinement — running it where the effects are "
            "impossible. That is a change to this tool, not to the guard. Until "
            "it lands, measure the predicate another way.",
            file=sys.stderr,
        )
        # Exit 2, never 0: a refusal that exits 0 lets a wrapper — or a reader
        # skimming a CI log — conclude the measurement succeeded.
        return 2

    names = [args.guard] if args.guard else sorted(n for n in GUARDS if GUARDS[n].safety.safe)
    refused = sorted(n for n in GUARDS if not GUARDS[n].safety.safe) if args.all else []
    if not names:
        print(
            "REFUSED: no guard in the table is replay-safe, so --all measured "
            "nothing. Exiting 2 rather than 0, because a run that measured "
            "nothing must not read as a clean sweep.",
            file=sys.stderr,
        )
        return 2

    corpus = load_corpus(rebuild=args.rebuild)
    available = len(corpus)
    corpus_incomplete = bool(getattr(corpus, "incomplete", False))
    corpus_skip = _skip_summary(
        int(getattr(corpus, "skipped_files", 0) or 0),
        int(getattr(corpus, "skipped_dirs", 0) or 0),
    )
    if args.limit is not None:
        corpus = corpus[: args.limit]
    if not corpus:
        # The same rule as the no-safe-guards refusal above, one level in. An
        # unreadable transcript tree, an empty cache file, or a tree holding no
        # Bash records all reach here with `corpus == []`, and every selected
        # guard would then print `blocked 0/0 (0.00%)` and report valid=True,
        # because `pct` is defined as 0.0 when n == 0 and nothing crashed. Exit 0
        # on that is the empty-success shape this file already refuses twice: a
        # run that measured NOTHING must not read as a clean sweep, and this is
        # the output most likely to be pasted into a PR body.
        print(
            "REFUSED: the corpus is empty, so every guard would print 0/0 "
            "(0.00%). Exiting 2 rather than 0, because a measurement of nothing "
            "must not read as a clean sweep. Try --rebuild.",
            file=sys.stderr,
        )
        return 2
    if len(corpus) == available:
        print(f"corpus: {available} unique real commands")
    else:
        # The denominator, ALWAYS, when a limit truncated the read. `--limit 500`
        # used to print "corpus: 500 unique real commands" against 149,385
        # available — a subset wearing the grammar of a full sweep, and the line
        # directly above a rate that gets pasted into PR bodies. This file already
        # refuses an empty corpus on exactly that reasoning; a truncated one is
        # the same failure with a number in it, which is the harder one to catch
        # because it looks like a measurement.
        print(
            f"corpus: {len(corpus)} of {available} unique real commands "
            f"(--limit {args.limit}) — a SUBSET, not this install's rate, and "
            f"the first {len(corpus)} in SORT ORDER rather than a sample: "
            f"_extract_commands returns sorted(seen), so a limited run is "
            f"biased toward whatever sorts lowest, not a random slice"
        )
    if corpus_incomplete:
        # On stdout, beside the count, for the same reason the provenance line
        # is here: the number is what gets pasted into a PR body, and a stderr
        # warning does not travel with it. No path: stdout is a public surface.
        print(
            f"    WARNING: INCOMPLETE corpus — {corpus_skip}; "
            "this build was not published as a complete cache"
        )
    provenance = _cache_provenance()
    if provenance:
        print(f"    {provenance}")
    print()

    if any(GUARDS[n].spawns_process for n in names):
        # Announced, not silent. The recorded rows carry no session flag, so the
        # harness has to choose one; it pins the variable ABSENT, and a rate
        # measured under one setting is not the rate under the other.
        print(
            "note: GENESIS_CC_SESSION is unset in the guard child. A dispatched "
            'session sets it to "1", which changes what the shell hooks do — '
            "these numbers are the interactive-session rates.",
        )

    invalid: list[str] = []
    for name in names:
        if not replay(name, corpus, args.jobs).valid:
            invalid.append(name)

    if refused:
        # Named, not omitted. A sweep that silently skipped guards reads as a
        # sweep that covered them.
        print(f"\nNOT MEASURED: {', '.join(refused)}")
        print("    run --list for why each is refused.")

    print(
        "\nA rate is not a verdict: 0 blocked reads the same for a correct guard "
        "and an inert one. Pair every number with a positive control.",
        file=sys.stderr,
    )
    if invalid:
        print(
            f"\nEXIT 2: {', '.join(invalid)} produced no valid measurement — see "
            "the RAISED/TIMED OUT lines above. The rates are printed because they "
            "help diagnose the cause, not because they can be quoted.",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    # Belt and braces, and deliberately kept even though nothing currently reads
    # it on this path: GREPPED 2026-09-10, the readers are src/genesis/env.py and
    # four scripts/genesis_*.py, and neither replayed guard imports any of them.
    # It is set only under __main__, so an importing caller is unaffected. Kept
    # rather than dropped because a guard added later that resolves the repo via
    # genesis.env would otherwise resolve it from the CWD the harness just moved.
    os.environ.setdefault("GENESIS_REPO_ROOT", str(_REPO))
    sys.exit(main())
