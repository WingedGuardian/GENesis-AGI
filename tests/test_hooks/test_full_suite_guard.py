"""Tests for scripts/hooks/full_suite_guard.py — block full-suite / whole-directory
local pytest runs (targeted = a specific file or a -k/-m selector).

The scaling regression check uses thread_time (CPU) rather than perf_counter (wall-clock)
so it is not inflated by cgroup CPU throttling.  The same quadratic detection logic is
preserved: an unbounded implementation would still show rapidly growing thread-time costs.

The prior guard only warned on path-LESS pytest and treated any arg containing '/'
as targeted, so a whole-directory run like `pytest tests/test_scripts/` (1285 tests)
sailed through silently. This guard blocks bare/dir runs (exit 2) with an explicit
`# full-suite-ok` override.
"""

from __future__ import annotations

import importlib.util
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

_WORKTREE = Path(__file__).resolve().parent.parent.parent
_SCRIPT = _WORKTREE / "scripts" / "hooks" / "full_suite_guard.py"
_PYTHON = sys.executable

_spec = importlib.util.spec_from_file_location("full_suite_guard", _SCRIPT)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

import shell_parse as sp  # noqa: E402 — scripts/hooks is on sys.path after _mod loads


class TestTargetsSpecificTest:
    """Pure-function matrix: does an arg list target a specific test (allow) or is
    it a bare/directory run (block)?"""

    def test_specific_file(self):
        assert _mod._targets_specific_test(["tests/foo/test_bar.py"])

    def test_nodeid(self):
        assert _mod._targets_specific_test(["tests/foo/test_bar.py::test_x"])

    def test_k_selector_separate(self):
        assert _mod._targets_specific_test(["tests/", "-k", "test_bar"])

    def test_k_selector_glued(self):
        assert _mod._targets_specific_test(["-ktest_bar"])

    def test_m_selector(self):
        assert _mod._targets_specific_test(["-m", "slow"])

    def test_bare_no_args(self):
        assert not _mod._targets_specific_test([])

    def test_flags_only(self):
        assert not _mod._targets_specific_test(["-v", "-q"])

    def test_directory_only(self):
        assert not _mod._targets_specific_test(["tests/test_scripts/"])

    def test_value_flag_then_dir(self):
        # -p consumes 'no:cacheprovider'; the remaining positional is a directory
        assert not _mod._targets_specific_test(
            ["tests/test_scripts/", "-q", "-p", "no:cacheprovider"]
        )

    def test_value_flag_then_file(self):
        assert _mod._targets_specific_test(["-p", "no:cacheprovider", "tests/foo.py"])

    def test_dir_with_dotpy_substring_not_targeted(self):
        # a directory that merely CONTAINS '.py' must not read as a file target
        assert not _mod._targets_specific_test(["tests/.pytest_cache/"])
        assert not _mod._targets_specific_test(["tests/foo.python_stuff/"])

    def test_pyargs_is_targeted(self):
        assert _mod._targets_specific_test(["--pyargs", "genesis.tests.test_mod"])

    def test_file_mixed_with_dir_not_targeted(self):
        # a specific file AND a bare directory still runs the WHOLE directory (pytest
        # unions positionals) → the OOM-inducing full run → block.
        assert not _mod._targets_specific_test(["tests/foo.py", "tests/"])
        assert not _mod._targets_specific_test(["tests/", "tests/foo.py"])

    def test_value_flag_path_value_then_file_allowed(self):
        # A path/glob-valued flag now in _VALUE_FLAGS (--basetemp/--confcutdir) consumes
        # its value, so the value is NOT mistaken for a directory positional and does not
        # wrongly block a run that names a real .py file. (The friction bug this PR fixes.)
        assert _mod._targets_specific_test(["tests/foo.py", "--basetemp", "/wt/.pytmp"])
        assert _mod._targets_specific_test(["--confcutdir", "/wt", "tests/foo.py"])

    def test_value_flag_dotpy_value_alone_still_blocks(self):
        # _VALUE_FLAGS earns its keep on the fail-OPEN direction too: a value ENDING in
        # .py (`-p foo.py`, `--doctest-glob '*.py'`) is the flag's value, not a test
        # target, so a bare run must still BLOCK — the value must not fake a `.py` file.
        assert not _mod._targets_specific_test(["-p", "foo.py"])
        assert not _mod._targets_specific_test(["--doctest-glob", "*.py"])

    def test_selector_with_dir_still_targeted(self):
        # a -k/-m selector narrows the run even when a directory is present
        assert _mod._targets_specific_test(["tests/", "-k", "test_bar"])


def _run_guard(command: str) -> subprocess.CompletedProcess:
    payload = json.dumps({"tool_input": {"command": command}, "tool_name": "Bash"})
    return subprocess.run(
        [_PYTHON, str(_SCRIPT)], input=payload, capture_output=True, text=True, timeout=15
    )


class TestLegacyPyTestSpelling:
    """`py.test` is pytest's other shipped console entry point (#1914)."""

    @pytest.mark.parametrize(
        "cmd",
        [
            "py.test tests/",
            "/venv/bin/py.test tests/",
            "uv run py.test tests/",
            "uvx py.test tests/",
            "python -m py.test tests/",
        ],
    )
    def test_untargeted_legacy_spelling_blocks(self, cmd):
        r = _run_guard(cmd)
        assert r.returncode == 2, f"FAIL-OPEN: {cmd!r} was allowed"

    @pytest.mark.parametrize(
        "cmd",
        [
            "py.test tests/foo.py",
            "py.test tests/ -k test_bar",
            "uv run py.test tests/foo.py",
            "python -m py.test tests/foo.py",
        ],
    )
    def test_targeted_legacy_spelling_is_allowed(self, cmd):
        assert _run_guard(cmd).returncode == 0, f"OVER-BLOCK: {cmd!r} was refused"

    def test_bounds_blind_leg_misses_the_legacy_spelling(self):
        """The fail-closed leg for a parse cut short by a bound (main(), guarded on
        `mentions(cmd, "pytest")`) never fires for `py.test`, because that literal
        is not a substring of "py.test" (#1914). The command below is otherwise the
        exact shape that leg exists to refuse: padded past MAX_COMMAND_CHARS so the
        parser returns no segments, carrying an unresolved-carrier `py.test` run
        that would itself block if the parser could see it."""
        filler = "x" * (sp.MAX_COMMAND_CHARS + 10)
        cmd = f"echo {filler}; uv --color always run py.test"
        r = _run_guard(cmd)
        assert r.returncode == 2, (
            f"FAIL-OPEN: a bounds-blind command naming the legacy `py.test` spelling "
            f"was allowed (returncode={r.returncode!r}); the fail-closed leg only "
            f"checks for the literal 'pytest' substring"
        )


class TestEndToEnd:
    # --- blocked: bare / whole-directory runs ---
    def test_bare_pytest_blocks(self):
        r = _run_guard("pytest -v")
        assert r.returncode == 2
        assert "BLOCKED" in r.stderr

    def test_whole_suite_root_blocks(self):
        assert _run_guard("pytest tests/").returncode == 2

    def test_directory_run_blocks(self):
        # the exact shape of the mistake this hook exists to prevent
        assert (
            _run_guard("python -m pytest tests/test_scripts/ -q -p no:cacheprovider").returncode
            == 2
        )

    def test_chained_full_suite_blocks(self):
        assert _run_guard("ruff check . && pytest -q").returncode == 2

    def test_nested_pytest_mention_blocks_but_targeted_control_is_allowed(self):
        hidden = "bash -c " + shlex.quote("echo ok # don't\npytest -q")
        assert _run_guard(hidden).returncode == 2
        assert _run_guard("pytest tests/test_hooks/test_full_suite_guard.py").returncode == 0

    # --- allowed: targeted runs ---
    def test_specific_file_allowed(self):
        r = _run_guard("pytest tests/test_hooks/test_full_suite_guard.py")
        assert r.returncode == 0, r.stderr

    def test_nodeid_allowed(self):
        assert _run_guard("pytest tests/foo/test_bar.py::test_x -q").returncode == 0

    def test_selector_allowed(self):
        assert _run_guard("pytest tests/ -k test_bar").returncode == 0

    def test_file_after_value_flag_allowed(self):
        assert _run_guard("python -m pytest -p no:cacheprovider tests/foo.py").returncode == 0

    # --- override + non-pytest ---
    def test_override_allows_dir_run(self):
        r = _run_guard("pytest tests/test_scripts/ -q  # full-suite-ok")
        assert r.returncode == 0, r.stderr

    def test_non_pytest_command_ignored(self):
        r = _run_guard("git status")
        assert r.returncode == 0
        assert r.stderr == ""

    def test_pytest_mention_in_quoted_grep_ignored(self):
        # must not fire on a grep whose pattern merely mentions pytest
        r = _run_guard("grep -rniE 'a|pytest|b' scripts/")
        assert r.returncode == 0

    def test_dotpy_substring_dir_blocks(self):
        # a directory containing '.py' as a substring must NOT bypass the block
        assert _run_guard("pytest tests/.pytest_cache/").returncode == 2
        assert _run_guard("python -m pytest tests/foo.python_stuff/").returncode == 2

    def test_pyargs_run_allowed(self):
        r = _run_guard("pytest --pyargs genesis.tests.test_mod")
        assert r.returncode == 0, r.stderr

    def test_file_plus_dir_blocks(self):
        # a file mixed with a whole directory runs the dir (pytest unions positionals)
        # → the OOM full run → must block (would fail-OPEN under `has_selector or has_file`).
        assert _run_guard("pytest tests/foo/test_bar.py tests/").returncode == 2

    def test_doctest_glob_py_value_with_dir_blocks(self):
        # a .py-glob flag value must not fake a file target and let a whole-dir run pass:
        # --doctest-glob consumes '*.py', leaving a bare tests/ directory run → block.
        assert _run_guard("pytest --doctest-glob '*.py' tests/").returncode == 2

    def test_value_flag_path_then_file_allowed_e2e(self):
        # the friction bug end-to-end: a path-valued flag (--basetemp) no longer
        # false-blocks a run that names a specific file.
        r = _run_guard("pytest tests/test_hooks/test_full_suite_guard.py --basetemp /tmp/x")
        assert r.returncode == 0, r.stderr

    def test_redirect_then_file_allowed(self):
        # post-#1455 a redirect (2>&1) is stripped from argv, so a named file still allows.
        assert _run_guard("pytest tests/foo/test_bar.py 2>&1").returncode == 0

    def test_redirect_target_py_no_file_still_blocks(self):
        # post-#1455 the redirect TARGET (errors.py) is stripped from argv, so this is a
        # bare pytest → BLOCK (no phantom .py file target).
        assert _run_guard("pytest 2> errors.py").returncode == 2


class TestUvCarrierBypasses:
    """Four reported shapes, all measured fail-OPEN before this change.

    The resolver models uv's option grammar to find the carried command, and that
    grammar is an OPEN set: every missing entry is the next round's finding, which
    is how this PR reached four. Two of them are closed by encoding CLOSED-set
    facts (`uv tool run` is a literal token pair; `pkg@version` is a documented
    spelling), one by removing a wrongly-listed boolean flag, and the residual —
    an unknown value-taking flag before `run` — by refusing to let an unresolved
    carrier read as clean.

    Recorded per-shape rather than as one loop so a regression names the spelling
    that broke.
    """

    @pytest.mark.parametrize(
        "cmd",
        [
            "pytest",
            "uv run pytest",
            "uv run --isolated pytest",  # --isolated is BOOLEAN in uv
            "uv --color always run pytest",  # unlisted value flag BEFORE run
            "uv --cache-dir /tmp/c run pytest",  # ditto, different flag
            "uv tool run pytest",  # documented uvx alias
            "uvx pytest@8.3.5",  # documented versioned name
            # A front-end value flag moves `tool run` off argv[1:3]; the versioned
            # name must still normalise, or the exe is `pytest@8.3.5` and matches
            # no gate. MEASURED fail-OPEN before the resolver reported the fact.
            "uv --directory /x tool run pytest@8.3.5",
            "uv --python 3.12 tool run pytest@8.3.5",
            "poetry run pytest",
            "uv run pytest tests/",  # whole-directory run
            # Skipping a value-flag's VALUE must not skip the command word after
            # it: `--with pytest-cov` names a dependency, `pytest` is still the
            # bare run. And `--isolated` is BOOLEAN, so nothing follows it to skip.
            "uv --color always run --with pytest-cov pytest",
            "uv --color always run --isolated pytest",
            # An `@` inside a DIRECTORY is not a version suffix. Splitting the whole
            # token resolved this to `python` — matching no gate at all.
            "uvx /opt/homebrew/opt/python@3.12/bin/pytest tests/",
        ],
    )
    def test_a_full_suite_run_is_blocked_through_every_carrier_spelling(self, cmd):
        assert _run_guard(cmd).returncode == 2, f"fail-OPEN: {cmd!r} was allowed"

    @pytest.mark.parametrize(
        "cmd",
        [
            "uv run pytest tests/foo.py",
            # Targeted THROUGH an unresolved carrier — the fail-closed leg must
            # still read the pytest args rather than blanket-blocking, or it
            # impedes ordinary work behind an exotic flag.
            "uv --color always run pytest tests/foo.py",
            "uvx pytest@8.3.5 tests/foo.py",
            "uv run pytest -k mytest",
            # Not a pytest run at all — a carrier doing something else must not
            # be caught by the carrier check.
            "uv pip install requests",
            # Installing/inspecting pytest is not RUNNING it. Scanning the whole
            # argv for the token blocked 206 of 746 generated carrier forms,
            # every one of them install-shaped, with a message telling the user
            # to target a specific file — advice that means nothing here.
            "uv pip install pytest",
            "uv pip uninstall pytest",
            "uv pip show pytest",
            "uv add pytest",
            "uv add --dev pytest",
            "uv remove pytest",
            "uv sync --extra pytest",
            "uv tool install pytest",
            # A value flag's VALUE is a dependency name, not the command. Reading
            # it as one refused a ruff run and a correctly TARGETED pytest run —
            # the shape that trains a session to reflex-append the override.
            "uv --color always run --with pytest ruff check .",
            "uv --color always run --with pytest pytest tests/foo.py",
            # The `run` walk skips value-flag values too, so a flag whose value is
            # the literal `run` no longer looks like the subcommand.
            "uv --directory run pip install pytest",
            "poetry add pytest",
            "poetry remove pytest",
            "pipenv install pytest",
            "pdm add pytest",
            "rye add pytest",
            "uv run ruff check .",
            # The carried executable is the first command after `run`; a later
            # pytest token is an argument to that program, not an invocation.
            "uv --color always run echo pytest",
            "uv --color always run ruff check pytest",
            "uvx echo pytest",
            # A mere textual MENTION is not an invocation.
            "echo pytest",
            "git commit -m 'run pytest later'",
        ],
    )
    def test_a_targeted_or_unrelated_command_is_not_over_blocked(self, cmd):
        assert _run_guard(cmd).returncode == 0, f"OVER-BLOCK: {cmd!r} was refused"

    def test_the_carrier_check_does_not_swallow_a_destructive_subcommand(self):
        """`uv rm -rf /` must still resolve to `uv`, not past it.

        The resolver deliberately gates on the `run` literal so a blanket
        positional-consuming entry cannot skip over `rm` and hide it from the
        destructive gate. Adding `tool run` must not weaken that, so this pins
        the neighbouring safety property the change could plausibly have broken.
        """
        from shell_parse import analyze

        seg = [s for s in analyze("uv rm -rf /") if s.depth == 0][0]
        assert seg.exe == "uv", seg.exe


class TestWrappedRuns:
    """A wrapper the resolver does not see through must not hide an untargeted run.

    MEASURED before wrappers were judged: `systemd-run --user --scope pytest -n 4`,
    `flock /tmp/l pytest` and `<python> -m genesis.hostmetrics run … -- pytest -n 4`
    all exited 0. Two exact rules now apply (see `_opaque_wrapper_ok` and
    `_hostmetrics_ok`); a recursive re-parse of wrapper text was escaped seventeen
    ways and went quadratic, so it is gone. Rows marked RESIDUAL are the documented
    cases rule 2 cannot block, asserted at their documented verdict.
    """

    _PY = "~/genesis/.venv/bin/python"
    _HM = f"{_PY} -m genesis.hostmetrics"
    _RUN = f"{_HM} run --name t --ram 2 --cpu 50"

    @pytest.mark.parametrize(
        "cmd",
        [
            # --- rule 2: an opaque wrapper mentioning pytest with no selector token
            "systemd-run --user --scope pytest -n 4",
            "systemd-run --user --scope -p MemoryMax=1G -- pytest",
            "systemd-run --user --scope -- sh -c 'pytest -q'",
            "systemd-run --user --scope py.test",
            "flock /tmp/l pytest",
            "flock -w 5 /tmp/l pytest tests/",
            "watch 'pytest -x'",
            "watch 'pytest;'",
            "eval 'pytest;'",
            "script -c 'pytest;' /dev/null",
            'script -c "pytest -n 4" -- /dev/null',
            "systemd-run --user --scope -- flock /tmp/l pytest",
            "eval 'pytest tests/x.py;' 'pytest -n 4'",
            # escapes of the re-parse design: the text is never parsed, only read
            "eval 'p=pytest; $p -n 4'",
            'eval "$(echo pytest)"',
            "eval \"'py''test'\"",
            "eval '(pytest)'",
            "eval pytest\\&",
            # only a TOP-LEVEL override counts; one inside the carried text does not
            "eval 'pytest tests/ # full-suite-ok\npytest -n 4'",
            "systemd-run --user --scope -- bash -c 'pytest # full-suite-ok'",
            # --- rule 2b: a selector token is present, but a pytest token's own args
            # are untargeted
            "systemd-run --user --scope --unit=x -p CPUQuota=50% python -m pytest tests/",
            'systemd-run --user --scope --description "pytest tests/x.py" pytest -n 4',
            'systemd-run --user --scope -p "Description=run pytest tests/x.py" pytest',
            "unshare -m pytest",
            # --- rule 3: hostmetrics run, argparse REMAINDER from the first bare word
            f"{_RUN} -- pytest -n 4",
            f"{_RUN} -- python -m pytest",
            f"{_RUN} --wait-until-fits 5 -- uv run pytest",
            f"{_RUN} -- nice -n 19 pytest tests/",
            f"{_RUN} pytest",
            f"{_RUN} pytest -- tests/",  # a later `--` belongs to the command
            f"{_HM} run --name t pytest tests/ -- -q",
            f"{_HM} run --json pytest -- -n 4",
            f"{_HM} run --cpu 50 pytest -x -- tests/",
            f"{_RUN} -- systemd-run --user --scope pytest",  # inner wrapper: rule 2
            f"{_RUN} -- uv --color always run pytest",
            # an option the walk cannot size falls back to rule 2 on the rest
            f"{_HM} run --na t --ram 2 --cpu 50 pytest -n 4",
            f"{_HM} run --name t --ra 2 -- pytest",
            f"{_HM} run --name t --wait 5 pytest",
        ],
    )
    def test_untargeted_run_inside_a_wrapper_blocks(self, cmd):
        r = _run_guard(cmd)
        assert r.returncode == 2, f"{cmd!r} was allowed: {r.stderr}"
        assert "BLOCKED" in r.stderr

    @pytest.mark.parametrize(
        "cmd",
        [
            "flock /tmp/l pytest tests/test_a.py",
            "systemd-run --user --scope pytest tests/x.py",
            "systemd-run --user --scope pytest -k foo",
            "systemd-run --user --scope -p MemoryMax=1G -- pytest -k foo",
            'script -c "pytest tests/test_a.py" /dev/null',  # /dev/null is not a dir here
            "systemd-run --user --scope /bin/true",
            "flock /tmp/l make -j8",
            f"{_HM} run --name pytest -- pytest tests/test_a.py",
            f"{_RUN} -- pytest tests/x.py -n 4",
            f"{_RUN} -- make -j8",
            f"{_RUN} --name pytest -- make -j8",  # the job's NAME is not its command
            f"{_RUN} -- echo pytest",
            f"{_HM} run --name=t --ram=2 --cpu=50 echo pytest",
            f"{_HM} run --name=t --ram=2 --cpu=50 --no-host make",
            f"{_HM} preflight --name pytest --ram 2 --cpu 50",
            f"{_HM} status pytest",
            "echo systemd-run pytest",
            "systemd-run --user --scope pytest -n 4  # full-suite-ok",
            f"{_RUN} -- pytest -n 4  # full-suite-ok",
            "eval 'pytest;'  # full-suite-ok",
        ],
    )
    def test_targeted_or_unrelated_wrapped_command_is_allowed(self, cmd):
        r = _run_guard(cmd)
        assert r.returncode == 0, f"{cmd!r} was blocked: {r.stderr}"

    @pytest.mark.parametrize(
        "cmd",
        [
            # the wrapper's OWN operand is a .py file, so rule 2a sees a selector, and
            # the only pytest-named token's args (`capture.py`) look targeted
            "script -c pytest capture.py",
            "script -qc 'pytest -n 4' log.py",
            "script -c 'pytest -n 4' -q out.py",
            "su -c 'pytest -n 4' tests/x.py",
            # the wrapper's own -m flag reads as a selector
            "unshare -m sh -c 'pytest -n 4'",
            # a quoted command string ending in .py is itself the selector token
            "eval 'pytest tests/ x.py'",
            # the general class: a sibling targeted run's selector or file satisfies it
            "eval 'pytest -n 4;' pytest tests/x.py",
            "eval pytest -k x '; pytest -n 4'",
        ],
    )
    def test_residual_wrapper_operand_reads_as_selector_is_allowed(self, cmd):
        assert _run_guard(cmd).returncode == 0, cmd

    @pytest.mark.parametrize(
        "cmd",
        [
            "watch -n 5 'ps aux | grep pytest'",
            "systemd-run --user --scope -- echo pytest",
            "systemd-run --user --scope --unit=pytest-probe /bin/true",
            "eval " + " ".join(["pytest", "-k", "x"] * 17),  # past _MAX_OPAQUE_RUNS
        ],
    )
    def test_known_over_block_a_mention_is_refused(self, cmd):
        assert _run_guard(cmd).returncode == 2, cmd
        assert _run_guard(f"{cmd}  # full-suite-ok").returncode == 0, cmd

    @pytest.mark.parametrize(
        "cmd",
        [
            "eval " + " ".join(["pytest"] * 1200),
            "eval " + " ".join(["pytest", "-k", "x"] * 1200),
            "eval " + " ".join(["pytest", "a.py"] * 1200),
        ],
    )
    def test_many_pytest_words_are_refused(self, cmd):
        assert _run_guard(cmd).returncode == 2

    def test_a_versioned_spec_is_still_the_runner(self):
        # `uvx NAME@8` names the runner with a version suffix (round-2 audit F3).
        cmd = "systemd-run --user --scope uvx pytest@8 tests/ x.py"
        assert _run_guard(cmd).returncode == 2

    def test_the_wrapper_rule_scales_linearly(self):
        # A ratio, not a wall-clock budget: absolute timings swing 100x with load.
        # Uncapped, 4x the words cost ~13x the time (quadratic); capped, ~flat.
        def cost(n):
            text = "eval " + " ".join(["pytest", "-k", "x"] * n)
            tokens = text.split()[1:]
            t0 = time.thread_time()
            for _ in range(5):
                _mod._opaque_wrapper_ok(text, tokens)
            return time.thread_time() - t0

        cost(50)  # warm up
        assert cost(1200) / max(cost(300), 1e-6) < 8
