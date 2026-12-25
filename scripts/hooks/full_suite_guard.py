"""PreToolUse hook: BLOCK a full-suite / whole-directory local pytest run.

Running a whole test directory locally on this shared box (let alone ``tests/``)
duplicates CI's authoritative full run and starves the live Genesis services —
which repeatedly OOM-killed the run mid-suite. Targeted local testing is a
SPECIFIC file (or a ``-k``/``-m`` selector); CI runs the full suite on every push.

This hook BLOCKS (exit 2) a pytest segment that targets no specific ``.py`` file
and no ``-k``/``-m`` selector — i.e. bare ``pytest`` / ``pytest -v`` or a bare
directory like ``tests/`` or ``tests/test_scripts/``. Detection routes through
``shell_parse.analyze`` (quote-aware), so a ``|pytest`` inside a quoted argument
is not misread as a run.

Allowed:
  - pytest tests/foo/test_bar.py            (a specific file / nodeid)
  - pytest tests/foo -k test_bar            (a -k/-m selector narrows the run)
  - pytest tests/foo.py --basetemp /wt      (a path-valued flag's value is not a target)
  - pytest tests/ -q  # full-suite-ok       (explicit override)
Blocked:
  - pytest -v                               (no path at all)
  - python -m pytest tests/test_scripts/    (a whole directory)
  - pytest tests/foo.py tests/              (a file + a whole dir still runs the dir)
  - systemd-run --user --scope pytest -n 4  (a wrapper does not hide the run)

Wrappers the resolver stops at get two exact rules, both single-pass and linear:
  - a re-parse launcher (eval/watch/script/systemd-run/flock/su/… —
    shell_parse._REPARSE_CARRIERS) is NOT re-parsed: if its text mentions pytest it
    is refused unless its argv carries a selector or a .py token and every pytest
    token in it is followed by a targeted arg list (see _opaque_wrapper_ok). NAMED
    RESIDUAL: a pytest inside a QUOTED token is never sized, so it passes whenever any
    argv token satisfies the selector test: the wrapper's own .py or -k/-m operand
    (`script -qc 'pytest -n 4' log.py`) or a sibling targeted run's
    (`eval 'pytest -n 4;' pytest tests/x.py`). Known over-block:
    `watch 'ps aux | grep pytest'` (override clears it).
  - `python -m genesis.hostmetrics run` is walked with its own closed option set and
    its argparse.REMAINDER command parsed once (see _hostmetrics_ok).
Only a top-level `# full-suite-ok` clears a refusal; one written inside a wrapper's
carried text does not.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import sys

# Self-locate so the sibling imports resolve whether CC runs this as a script or
# it is imported as a module for tests.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from hook_input import degraded_exit, field, read_payload  # noqa: E402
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
            "GUARD DEGRADED (full_suite_guard): shared hook_input is incompatible; "
            "BLOCKING until the hook tree is repaired.\n"
        )
        sys.stderr.flush()
    except BaseException:  # noqa: BLE001 — diagnostics cannot change fail direction.
        pass
    os._exit(2)

# DEGRADED-path mention set, defined ABOVE the guarded import so it survives that
# import failing. This guard exited 1 — NON-blocking — on a poisoned tree until now,
# and what it protects is a shared box: its own refusal message records that an
# untargeted run has repeatedly OOM-killed the suite and starved the live services.
#
# PRICE, stated rather than discovered: MEASURED over 74,282 real commands, 7,906
# (10.64%) mention pytest, and while the tree is broken every one of them is refused —
# including the TARGETED runs this guard normally allows. That is heavy, and it is
# still the right direction here: the refusal is loud and one repair away, where the
# fail-open is a box-wide stall. It is also why the background-pipe guard is NOT wired
# the same way: its only usable token is the pipe character, at 70.30%, which would
# leave the broken state unrepairable rather than merely inconvenient.
_DEGRADED_GATED = r"\bpytest\b"

try:
    from shell_parse import (  # noqa: E402
        _REPARSE_CARRIERS,
        _RUN_CARRIER_VALUE_FLAGS,
        Segment,
        _basename,
        analyze_checked,
        has_trailing_override,
        is_pytest_invocation,
        mentions,
    )
except Exception as _exc:  # noqa: BLE001 — exit 1 is NON-blocking; see degraded_exit.
    if __name__ != "__main__":
        raise
    degraded_exit("full_suite_guard", gated=_DEGRADED_GATED, exc=_exc)

try:  # noqa: E402
    import discarded_write
except Exception:  # noqa: BLE001 — GUARDED: an unguarded import failure would abort
    # module load → exit 1 → CC reads non-2 as NON-blocking → the full suite RUNS.
    discarded_write = None  # type: ignore[assignment]

_OVERRIDE = "full-suite-ok"

# pytest flags that consume the FOLLOWING token as their value, so that value is not
# mistaken for a positional. This matters because _targets_specific_test blocks on a
# bare-directory positional: a path/glob-valued flag's separate-token value
# (``--basetemp /wt``, ``--doctest-glob '*.py'``) would otherwise look like a directory
# (a WRONG block) or a .py file (a FAIL-OPEN). The path/glob-valued built-ins below are
# taken from ``pytest --help``. Non-exhaustive BY DESIGN: an UNLISTED value-flag whose
# separate-token value is a non-.py string falls back to a safe BLOCK (a false-block,
# overridable with ``# full-suite-ok``) — never a fail-open. The one fail-open risk is a
# value ENDING in .py, so the .py-glob flag ``--doctest-glob`` is listed explicitly.
_VALUE_FLAGS = {
    # config + common plugin flags (values are not paths)
    "-p",
    "-c",
    "-W",
    "-o",
    "-n",
    "--tb",
    "--timeout",
    "--override-ini",
    "--deselect",
    "--maxfail",
    # path / dir / glob-valued built-ins (pytest --help) — the false-block-prone ones
    "--rootdir",
    "--basetemp",
    "--confcutdir",
    "--config-file",
    "--ignore",
    "--ignore-glob",
    "--doctest-glob",
    "--junit-xml",
    "--junitxml",
    "--log-file",
}


def _pytest_args(seg: Segment) -> list[str]:
    """Positional+flag args AFTER the pytest command word (entrypoint stripped)."""
    argv = seg.argv
    if _basename(seg.exe) in ("pytest", "py.test"):
        return argv[1:]  # drop argv[0] entrypoint (may be a /path/to/pytest)
    for i, tok in enumerate(argv):
        if tok == "-m" and i + 1 < len(argv) and argv[i + 1] in ("pytest", "py.test"):
            return argv[i + 2 :]
    return argv  # unreachable when is_pytest_invocation(seg) is True


def _is_selector(arg: str) -> bool:
    """A -k/-m selector (separate value, =form, or glued) or --pyargs: narrows the run."""
    return arg in ("-k", "-m", "--pyargs") or arg.startswith(("-k", "-m", "--keyword"))


def _is_test_file(arg: str) -> bool:
    """A real .py file or nodeid — NOT a mere substring, so a directory like
    tests/.pytest_cache/ or foo.python_stuff/ counts as a directory, not a file."""
    return arg.endswith(".py") or ".py::" in arg


def _targets_specific_test(args: list[str]) -> bool:
    """True if this pytest arg list is a TARGETED run (allow), False for a bare or
    directory-touching run (block).

    Targeted = a -k/-m/--pyargs selector, OR at least one specific .py file/nodeid
    and NO bare-directory positional. A file mixed with a directory
    (``pytest tests/foo.py tests/``) still runs the WHOLE directory — pytest UNIONS
    positionals, so a named file does not narrow the run; it remains the OOM-inducing
    full run this guard exists to stop, and therefore blocks. Distinguishing a real
    directory positional from a value-flag's path value (``--basetemp /wt``) is the job
    of ``_VALUE_FLAGS`` (which consumes the value); an unlisted value-flag falls back to
    a safe BLOCK, never a fail-open (see the ``_VALUE_FLAGS`` note).
    """
    has_selector = False
    has_file = False
    has_dir = False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("-"):
            # a -k/-m selector (separate value, =form, or glued) narrows the run
            if _is_selector(arg):
                has_selector = True
            elif arg in _VALUE_FLAGS:
                i += 2  # skip the flag AND its value
                continue
            i += 1
            continue
        if _is_test_file(arg):
            has_file = True
        else:
            has_dir = True  # a bare directory / non-file positional path
        i += 1
    return has_selector or (has_file and not has_dir)


#: Front-ends that can carry another command. If the resolver could not see PAST
#: one of these, the segment is UNRESOLVED — which is not the same as clean.
_CARRIER_EXES = frozenset({"uv", "uvx", "poetry", "hatch", "pdm", "pipenv", "rye"})

#: Carriers this set deliberately LACKS, with the reason each is elsewhere's
#: problem — test_carrier_sets fails when a union member is absent without a
#: recorded reason (#2232), so an omission can no longer pose as a decision.
_NOT_A_RUN_FRONTEND = (
    "not a package-manager `run` front-end — this set gates the literal "
    "`run` subcommand only"
)
_REPARSE_JUDGED_ELSEWHERE = (
    "a re-parse launcher (shell_parse._REPARSE_CARRIERS) — not a `run` front-end; "
    "the command it carries is judged by _opaque_wrapper_ok instead"
)
_CARRIER_EXCLUDES: dict[str, str] = {
    # re-parse launchers — taken from the set itself, so the reason stays true
    **{name: _REPARSE_JUDGED_ELSEWHERE for name in _REPARSE_CARRIERS},
    **{
        name: _NOT_A_RUN_FRONTEND
        for name in (
            # remote / argv-visible carriers — worktree_cwd_guard._CARRIER_NAMES
            "ssh", "find", "parallel", "docker", "xargs",
            # nested shells — destructive_command_guard._NESTED_SHELLS
            "bash", "sh", "dash", "zsh", "ksh", "ash",
        )
    },
}


def _carried_pytest_args(seg: Segment) -> list[str] | None:
    """Args after a carried pytest executable inside an UNRESOLVED carrier, else None.

    The resolver models uv's option grammar to find the carried command, and that
    grammar is an OPEN set: a value-taking flag before `run` swallows `run`
    itself, so the carrier stays opaque and the segment resolves to `uv`.
    MEASURED: `uv --color always run pytest` was ALLOWED where `uv run pytest`
    blocks. Four such gaps were reported on this PR alone, which is the signature
    of enumerating someone else's CLI rather than a list that was merely short.

    So this does not extend the grammar. It identifies the first command token
    after the literal ``run`` and hands its following tokens to the SAME
    `_targets_specific_test` used on a resolved run. Scanning every later token
    is incorrect: ``uv --color always run echo pytest`` runs ``echo``, while
    ``pytest`` is only its argument.

    The scan starts AFTER the `run` literal, because a `pytest` token ahead of it
    is a package NAME, not an invocation. MEASURED on this PR's own tree: scanning
    the whole argv blocked 18 install/inspect commands — `uv pip install pytest`,
    `uv add pytest`, `poetry add pytest`, `pipenv install pytest`, `pdm remove
    pytest`, `uv pip show pytest` — with a message telling the user to target a
    specific file, advice that means nothing for an install. Requiring the literal
    keeps the whole fail-open set closed: `uv --color always run pytest` and
    `uv --cache-dir /tmp/c run pytest` both carry `run` AHEAD of the token, which
    is exactly why the closed question beats modelling the flag grammar. `uvx`
    takes the command directly and has no subcommand to require.

    Both walks skip a value-flag's VALUE, using the SAME list the resolver walks
    with. That is one grammar dependency back, taken deliberately, because the
    unlisted-flag direction of this list is the safe one: a missing entry costs an
    extra token read (an over-block, overridable), while the list's one dangerous
    direction — a BOOLEAN flag wrongly listed — is the failure `--isolated` already
    taught this module, and is guarded there. Without the skip, a package NAME
    passed to a flag was read as the command: MEASURED, `uv --color always run
    --with pytest ruff check .` (a ruff run) and `uv --color always run --with
    pytest pytest tests/foo.py` (a correctly TARGETED run) both blocked.

    SECOND KNOWN RESIDUAL, also safe direction, and it is the price of the
    confidence rule below: once the walk meets an option it cannot size, it stops
    claiming to know which bare word is the command and looks for a `pytest`
    token among the rest. So `uvx --allow-insecure-host h echo pytest` — which
    runs `echo` — is refused. That is the same over-read the docstring above
    rejects for the CONFIDENT case, accepted here only because confidence is
    gone: the alternative is committing to the flag's value and allowing the
    whole-suite run this function exists to stop. It costs a refusal
    `# full-suite-ok` clears.

    It is narrower than it first looks, and the narrowing was MEASURED rather
    than assumed — the first example written here was wrong and a test caught it.
    The option must be unknown to BOTH this list and the resolver's `uvx` wrapper
    spec. A flag only the resolver lacks (`--directory`) leaves the segment on
    the carrier, but THIS walk still sizes it, stays confident, and reads `echo`
    as the command exactly as before.

    KNOWN RESIDUAL, safe direction: the `run` walk skips only flags it knows, so a
    literal `run` reached as an unlisted flag's value still ends the walk —
    `uv pip install --target run pytest` over-blocks. It is an install into a
    directory named `run`, it is refused rather than allowed, and `# full-suite-ok`
    clears it. Closing it needs pip's grammar, which is the open set this function
    exists to avoid.

    Returns None when the segment is not a carrier, carries no `run` subcommand,
    or carries a command other than pytest — `uv pip install requests` must stay
    allowed.
    """
    if _basename(seg.exe) not in _CARRIER_EXES:
        return None  # resolved to a real command (or not a carrier at all)
    argv = seg.argv
    i = 1
    if _basename(seg.exe) != "uvx":
        # `uv pip install pytest` installs pytest, it does not run it — only a
        # `run` subcommand carries a command. (`uvx` takes the command directly.)
        while i < len(argv):
            tok = argv[i]
            if tok in _RUN_CARRIER_VALUE_FLAGS and "=" not in tok:
                i += 2  # a flag's value is never the subcommand
                continue
            if tok == "run":
                i += 1
                break
            i += 1
        else:
            return None
    confident = True
    while i < len(argv):
        tok = argv[i]
        if tok in _RUN_CARRIER_VALUE_FLAGS and "=" not in tok:
            i += 2  # `--with pytest` names a DEPENDENCY, not the command being run
            continue
        if tok.startswith("-"):
            # An option of unknown arity. From here the walk can no longer say
            # WHICH bare word is the command, because the next one may be this
            # flag's value — so it stops treating the first bare word as the
            # answer. Committing to it is the fail-OPEN reading: MEASURED,
            # `uvx --directory /tmp pytest` resolved `tmp`, concluded "not
            # pytest" and exited 0 where `uvx pytest` exits 2.
            confident = confident and "=" in tok
            i += 1
            continue
        if _basename(tok).split("@", 1)[0] not in ("pytest", "py.test"):  # uv permits `pytest@8`
            if confident:
                return None  # the command is known, and it is not pytest
            i += 1  # unsure which token is the command — keep looking for one
            continue
        return argv[i + 1 :]
    return None


#: Value-taking options of `genesis.hostmetrics run` — this repo's own argparse, so
#: a CLOSED set — skipped so that a value such as `--name pytest` is never read as
#: the command the wrapper launches.
_HOSTMETRICS_VALUE_FLAGS = frozenset(
    {
        "--name",
        "--ram",
        "--cpu",
        "--disk",
        "--cpu-window",
        "--wait-until-fits",
        "--slice",
        "--approved-over-line",
    }
)
#: The other options of `genesis.hostmetrics run` (boolean). Together with
#: `_HOSTMETRICS_VALUE_FLAGS` this is its whole grammar (the parser in
#: `src/genesis/hostmetrics/__main__.py`, added by #2944; change both together);
#: that parser sets `allow_abbrev=False`, so an option outside both (a flag added later) is one the
#: walk cannot size, and it stops trusting its reading of which word is the command.
_HOSTMETRICS_BOOL_FLAGS = frozenset({"--json", "--no-host", "--assume-default", "-h", "--help"})

#: The word a wrapper rule looks for in text it does not parse.
_PYTEST_WORD = re.compile(r"\bpy\.?test\b")
#: Most pytest tokens one opaque wrapper may carry before it is refused outright.
_MAX_OPAQUE_RUNS = 16


def _hostmetrics_run_start(argv: list[str]) -> int | None:
    """Index just past `run` in `<python> -m genesis.hostmetrics run …`, else None."""
    for i in range(len(argv) - 2):
        if argv[i] == "-m" and argv[i + 1] == "genesis.hostmetrics":
            return i + 3 if argv[i + 2] == "run" else None
    return None


def _opaque_wrapper_ok(text: str, tokens: list[str]) -> bool:
    """Rule for a wrapper whose carried command is NOT parsed (single pass, linear).

    The resolver stops at the re-parse launchers (`shell_parse._REPARSE_CARRIERS`:
    `eval`, `watch`, `script`, `systemd-run`, `flock`, `su`, …), so the pytest such a
    wrapper carries never reaches `is_pytest_invocation`. Their grammars, and the
    shell text they re-parse, are deliberately not modelled: an earlier recursive
    re-parse was escaped seventeen ways and went quadratic. Instead, when `text`
    mentions pytest/py.test as a word, the segment is refused UNLESS
      (a) some token in `tokens` is a selector or a test file (`_is_selector` /
          `_is_test_file` — the same predicates `_targets_specific_test` uses), and
      (b) for every token that IS a pytest executable, the tokens after it pass
          `_targets_specific_test`.

    NAMED RESIDUAL (allow): a wrapper whose own operand coincidentally is a `.py`
    file or a `-k`/`-m` token satisfies (a) without narrowing the carried run —
    `script -qc 'pytest -n 4' log.py`, `su -c 'pytest -n 4' tests/x.py`,
    `unshare -m sh -c 'pytest -n 4'`. Likewise a quoted command string that itself ends in
    `.py` (`eval 'pytest tests/ x.py'`) counts as the selector, because the text
    inside a token is not parsed. The general class: a pytest inside a quoted token
    is never sized, so ANY token satisfying (a) lets it through, including a
    sibling targeted run's own selector or file (`eval 'pytest -n 4;' pytest tests/x.py`,
    `eval pytest -k x '; pytest -n 4'`).
    KNOWN OVER-BLOCK (refuse, `# full-suite-ok` clears): any mention of the word,
    e.g. `watch -n 5 'ps aux | grep pytest'`, `systemd-run --unit=pytest-x /bin/true`;
    and more than `_MAX_OPAQUE_RUNS` pytest tokens in one wrapper, because (b) costs
    one `_targets_specific_test` walk per token — unbounded, that is quadratic
    (MEASURED: `eval` + 1,200 × `pytest -k x` took 1.1 s; the hook fails open at 10 s).
    """
    if not mentions(text, _PYTEST_WORD):
        return True
    if not any(_is_selector(t) or _is_test_file(t) for t in tokens):
        return False
    starts = [
        j + 1
        for j, tok in enumerate(tokens)
        if _basename(tok).split("@", 1)[0] in ("pytest", "py.test")  # uvx pytest@8
    ]
    if len(starts) > _MAX_OPAQUE_RUNS:
        return False  # keeps (b) linear; refusing is the safe direction
    return all(_targets_specific_test(tokens[j:]) for j in starts)


def _hostmetrics_ok(argv: list[str], run_at: int) -> bool:
    """Judge the command `genesis.hostmetrics run` launches; `run_at` is past `run`.

    Mirrors the parser in `genesis/hostmetrics/__main__.py`: the command is an
    `argparse.REMAINDER`, so it starts at the FIRST bare word (everything after it,
    a later `--` included, belongs to the command), or after a `--` met as the first
    command word — only that LEADING `--` is stripped. MEASURED escapes of the
    previous split-at-any-`--` reading: `run --cpu 50 pytest -x -- tests/` and
    `run --json pytest -- -n 4` were allowed.

    An option the walk cannot size loses confidence: the rest is judged by
    `_opaque_wrapper_ok`. A sized command is parsed ONCE and judged like a
    top-level one; a wrapper inside it gets the opaque rule, never another parse.
    """
    rest = argv[run_at:]
    k = 0
    while k < len(rest):
        tok = rest[k]
        if tok == "--":
            k += 1
            break
        if tok in _HOSTMETRICS_VALUE_FLAGS:
            k += 2
            continue
        if tok.split("=", 1)[0] in _HOSTMETRICS_VALUE_FLAGS | _HOSTMETRICS_BOOL_FLAGS:
            k += 1
            continue
        if tok.startswith("-"):
            return _opaque_wrapper_ok(shlex.join(rest[k:]), rest[k:])
        break
    text = shlex.join(rest[k:])
    if not text:
        return True  # no command: hostmetrics refuses to run
    try:
        inner, blind = analyze_checked(text)
    except Exception:  # noqa: BLE001 — unreadable carried text is judged, not skipped
        return not mentions(text, _PYTEST_WORD)
    if blind is not None and blind.bounds_induced and mentions(text, _PYTEST_WORD):
        return False
    return all(_segment_ok(s, nested=True) for s in inner)


def _segment_ok(seg: Segment, nested: bool = False) -> bool:
    """False when `seg` runs (or a wrapper of it carries) an untargeted pytest."""
    if is_pytest_invocation(seg):
        return _targets_specific_test(_pytest_args(seg))
    carried = _carried_pytest_args(seg)  # unresolved `uv … run` etc.: same rule
    if carried is not None:
        return _targets_specific_test(carried)
    if _basename(seg.exe) in _REPARSE_CARRIERS:
        return _opaque_wrapper_ok(seg.raw, seg.argv[1:])
    if seg.exe.startswith("python"):
        run_at = _hostmetrics_run_start(seg.argv)
        if run_at is not None:
            if nested:  # no further recursion
                return _opaque_wrapper_ok(seg.raw, seg.argv[run_at:])
            return _hostmetrics_ok(seg.argv, run_at)
    return True


def main() -> None:
    cmd = field(read_payload(), "command")
    if discarded_write is not None:
        with contextlib.suppress(Exception):  # not run_guard-wrapped: a raise here exits 1 = NON-blocking
            discarded_write.remember(cmd)
    if not cmd:
        return
    try:
        segments, blind = analyze_checked(cmd)
    except Exception:
        return  # parse failure → fail open; never wrongly block a legit command

    # A parse cut short by one of shell_parse's BOUNDS is not evidence there is no
    # pytest run in here. This guard's fail-open posture is about a command it cannot
    # read AT ALL; a bound does not raise, it quietly returns fewer segments, so
    # reading that as "no pytest" turned a refusal into an allow. MEASURED before this
    # call was switched: a bare `pytest` nested 9 deep went from refused to allowed.
    #
    # `untokenizable` is deliberately EXCLUDED — it predates the bounds, this guard
    # already allowed those, and failing closed on it would newly refuse 161 of 3,222
    # real pytest-mentioning commands (against 0 for the bounds). Restore what the
    # bound took; do not widen under cover of the same edit.
    #
    # BOTH bounds refuse. There is no per-axis severity to consult, for the reason
    # documented at length in git_discard_guard._clean_violation. This guard's only
    # verdicts are BLOCK and ALLOW; it cannot ask. For a guard with no third option,
    # softening an axis is not "a lighter verdict", it is a silent permit, and the
    # sibling layer that was supposed to cover the softened case did not.
    # Cost of refusing both bounds: 0 of 45,956 real commands reach either. A line
    # continuation is ordinary input and takes this branch too — its cost is
    # measured at `shell_parse._BLIND_CONTINUATION`.
    # `mentions`, not the raw text: a line continuation is a bounds-type blind
    # spot too, and when it falls inside the word the raw text no longer spells the
    # name — the one case where this branch fires without it.
    if blind is not None and blind.bounds_induced and mentions(cmd, _PYTEST_WORD):
        print(
            f"BLOCKED: this command {blind.cause}, so this guard cannot check whether "
            f"the pytest run inside it is targeted — and an untargeted full-suite run "
            f"starves the live services on this shared box. To proceed: {blind.hint}. "
            f"Run the pytest on its own line and it will be checked precisely; "
            f"'# full-suite-ok' still works on the parsed path.",
            file=sys.stderr,
        )
        if discarded_write is not None:
            with contextlib.suppress(Exception):  # not run_guard-wrapped: a raise here exits 1 = NON-blocking
                discarded_write.warn()
        sys.exit(2)

    # Block if ANY segment runs an untargeted pytest — directly, through an
    # unresolved carrier, or inside a wrapper (systemd-run, flock, hostmetrics run, …).
    if all(_segment_ok(s) for s in segments):
        return
    if any(has_trailing_override(s.raw, _OVERRIDE) for s in segments):
        return  # explicit opt-in to a local full/dir run

    print(
        "BLOCKED: full-suite / whole-directory pytest run. On this shared box the "
        "full suite duplicates CI and starves the live services (it was OOM-killed "
        "mid-run). Target a specific file (pytest tests/path/test_x.py) or a -k/-m "
        "selector, and let CI run the full suite on push. If you truly need the "
        f"local full run, append '# {_OVERRIDE}' to the command.",
        file=sys.stderr,
    )
    if discarded_write is not None:
        with contextlib.suppress(Exception):  # not run_guard-wrapped: a raise here exits 1 = NON-blocking
            discarded_write.warn()
    sys.exit(2)


if __name__ == "__main__":
    main()
