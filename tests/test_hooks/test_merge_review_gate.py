"""Tests for the review findings merge gate in git_push_guard.py.

The gate blocks `gh pr merge` when automated review comments contain
unresolved ERROR/[P1]/HARD BLOCK findings. It fail-opens on API errors
or missing comments.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.test_hooks.conftest import OffDiffLock


@pytest.fixture(autouse=True)
def _hermetic_pr_files(monkeypatch):
    """Hermetic default for the hook-surface override gate's changed-files read:
    without this, force-path tests hit a LIVE `gh api pulls/N/files` call —
    green locally (gh authenticated; PR "1" of the cwd repo answers) and red in
    CI (call fails -> fail-closed block). Tests override per-case."""
    monkeypatch.setenv(
        "_TEST_GH_PR_FILES", '{"filename": "src/benign.py", "previous_filename": null}'
    )

# Resolve the hook script path
_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"
_GUARD = _SCRIPTS / "git_push_guard.py"

sys.path.insert(0, str(_SCRIPTS))
from shell_parse import (  # noqa: E402
    analyze,
    gh_pr_subcommand,
    git_subcommand,
    has_trailing_override,
)


def _push_seg(command: str):
    """The git-push Segment parsed from a command string (for argv-based helpers)."""
    return next(
        s for s in analyze(command) if s.exe == "git" and git_subcommand(s.argv) == "push"
    )


def _run_guard(
    command: str, *, mock_gh_output: str = "", mock_gh_rc: int = 0
) -> subprocess.CompletedProcess:
    """Run git_push_guard.py with a mock gh api response.

    We patch subprocess.run inside the hook to intercept gh api calls
    while still letting other subprocess calls (like git branch) work.
    """
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_TOOL_INPUT"}
    # Inject mock response via env var — the test wrapper reads it
    env["_TEST_GH_API_OUTPUT"] = mock_gh_output
    env["_TEST_GH_API_RC"] = str(mock_gh_rc)

    # Deliver the command via the real contract: full payload on stdin, nested
    # under tool_input.
    payload = json.dumps(
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
    )
    result = subprocess.run(
        [sys.executable, str(_GUARD)],
        input=payload,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return result


# ── Import the module directly for unit testing ──────────────────────


@pytest.fixture(scope="module")
def guard_module():
    """Import git_push_guard as a module for direct function testing."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("git_push_guard", _GUARD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# (The required-CI-workflow seam pin lives in tests/test_hooks/conftest.py —
# one shared autouse fixture, not a per-file replica.)


def _rc(code: int) -> subprocess.CompletedProcess:
    """A fake CompletedProcess carrying just a returncode."""
    return subprocess.CompletedProcess(args=[], returncode=code)


def _proc(code: int, out: str = "") -> subprocess.CompletedProcess:
    """A fake CompletedProcess carrying a returncode and stdout."""
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=out)


def _argv_for_endpoint(run_mock, endpoint: str) -> list[str]:
    """The argv of the mocked ``subprocess.run`` call that fetched ``endpoint``.

    The inline finding scan issues MORE THAN ONE gh call (``pulls/N/comments``
    for inline findings, ``pulls/N/reviews`` for the outside-diff channel), so
    ``run_mock.call_args`` — the LAST call — is not reliably the one a given
    assertion is about. Selecting by endpoint makes the test say which request
    it grades; a test that graded whichever call happened to be last would go
    green or red for reasons unrelated to its own name.
    """
    for call in run_mock.call_args_list:
        argv = call[0][0] if call[0] else []
        if any(endpoint in str(tok) for tok in argv):
            return list(argv)
    raise AssertionError(
        f"no mocked subprocess call fetched {endpoint!r}; "
        f"calls were: {[c[0][0] if c[0] else [] for c in run_mock.call_args_list]}"
    )


def _config_run(values: dict, default: tuple = (1, "")):
    """A ``subprocess.run`` side_effect mapping a git-config KEY (the last argv
    token) to ``(rc, stdout)``. Unlisted keys resolve to ``default`` = ``(1, "")``
    (git's "unset" signal). Order/count-independent — robust to how many config
    reads _push_config_is_simple performs.

    ``git remote get-url [--push] --all <remote>`` (the push-URL-vs-probe check)
    is keyed as ``get-url`` / ``get-url --push`` and defaults to one identical
    URL for both, i.e. no pushurl / pushInsteadOf divergence. ``git rev-parse
    --git-common-dir`` (the legacy remote-file check) resolves to a directory
    that does not exist, i.e. no legacy remote file."""

    def run(argv, **kwargs):
        if "--git-common-dir" in argv:
            return _proc(0, "/nonexistent-git-common-dir")
        if "get-url" in argv:
            key = "get-url --push" if "--push" in argv else "get-url"
            rc, out = values.get(key, (0, "https://example.invalid/r.git"))
            return _proc(rc, out)
        key = argv[-1]
        rc, out = values.get(key, default)
        return _proc(rc, out)

    return run


class TestPrCreateHeadRaw:
    """_pr_create_head_raw returns the RAW --head / -H / --head= value (owner:
    prefix intact), or None. Presence of ANY --head means gh skips push/fork."""

    def test_none_when_no_head(self, guard_module):
        assert guard_module._pr_create_head_raw(["gh", "pr", "create", "--title", "x"]) is None

    def test_head_space_value(self, guard_module):
        assert guard_module._pr_create_head_raw(["gh", "pr", "create", "--head", "feat"]) == "feat"

    def test_head_short_flag(self, guard_module):
        assert guard_module._pr_create_head_raw(["gh", "pr", "create", "-H", "feat"]) == "feat"

    def test_head_equals(self, guard_module):
        assert guard_module._pr_create_head_raw(["gh", "pr", "create", "--head=feat"]) == "feat"

    def test_head_owner_kept_raw(self, guard_module):
        got = guard_module._pr_create_head_raw(["gh", "pr", "create", "--head", "someone:feat"])
        assert got == "someone:feat"

    def test_last_value_wins(self, guard_module):
        # gh's pflag applies last-value-wins for a repeated string flag, so the
        # parser must return the LAST occurrence — not the first.
        assert (
            guard_module._pr_create_head_raw(["gh", "pr", "create", "--head", "a", "--head=b"])
            == "b"
        )
        assert (
            guard_module._pr_create_head_raw(["gh", "pr", "create", "--head", "real", "--head="])
            == ""
        )


class TestPrCreateWouldPublish:
    """Only a create with NO --head can publish (gh may push the current branch
    when it isn't fully on the remote). Any explicit --head makes gh skip
    push/fork → un-gate, no git touched. The implicit case is verified against the
    ACTUAL remote via git ls-remote (not the stale-prone local tracking ref).
    subprocess mocked for determinism. Implicit call order: rev-parse HEAD,
    ls-remote --heads origin <current>, merge-base --is-ancestor HEAD <remote_sha>."""

    def test_explicit_head_never_publishes(self, guard_module):
        # gh --help: "Use --head to explicitly skip any forking or pushing
        # behavior." So ANY explicit head un-gates WITHOUT touching git — incl. a
        # cross-fork owner:branch head (gh can't push to a fork we don't control).
        for argv in (
            ["gh", "pr", "create", "--head", "feat"],
            ["gh", "pr", "create", "-H", "feat"],
            ["gh", "pr", "create", "--head=feat"],
            ["gh", "pr", "create", "--head", "alice:feat"],
        ):
            with patch.object(guard_module.subprocess, "run", side_effect=AssertionError) as run:
                assert guard_module._pr_create_would_publish(argv) is False
            assert run.call_count == 0  # short-circuits before any git call

    def test_untrusted_head_falls_through_to_gate(self, guard_module):
        # Regression (both reviewers): a head that gh would treat as EMPTY, or one
        # we can't verify statically, must NOT un-gate — it falls through to the
        # implicit current-branch push path. Covered:
        #   - literal empty (`--head=` / `--head ""`) → gh's HeadBranch == "";
        #   - repeated flag, LAST value empty → gh's last-wins → "";
        #   - shell-expansion value (`$BRANCH` / `$(...)` / backtick) → may resolve
        #     empty at runtime, unseeable here.
        # With the current branch unknown, each falls through and GATES (not un-gate).
        for argv in (
            ["gh", "pr", "create", "--head="],
            ["gh", "pr", "create", "--head", ""],
            ["gh", "pr", "create", "--head", "real", "--head="],  # last-value-wins
            ["gh", "pr", "create", "--head", "$BRANCH"],  # shell variable
            ["gh", "pr", "create", "--head", "$(git rev-parse --abbrev-ref HEAD)"],
            ["gh", "pr", "create", "--head", "`echo x`"],  # backtick substitution
        ):
            with patch.object(guard_module, "_current_branch", return_value=None):
                assert guard_module._pr_create_would_publish(argv) is True, argv

    def test_no_branch_gates(self, guard_module):
        with patch.object(guard_module, "_current_branch", return_value=None):
            assert guard_module._pr_create_would_publish(["gh", "pr", "create"]) is True

    def test_empty_head_sha_gates(self, guard_module):
        # rev-parse HEAD empty (unborn / odd state) → can't resolve → gate.
        with (
            patch.object(guard_module, "_current_branch", return_value="feat"),
            patch.object(guard_module.subprocess, "run", side_effect=[_proc(0, "")]),
        ):
            assert guard_module._pr_create_would_publish(["gh", "pr", "create"]) is True

    def test_current_branch_absent_on_remote_gates(self, guard_module):
        # ls-remote returns NO matching ref → current branch not pushed → gate.
        with (
            patch.object(guard_module, "_current_branch", return_value="feat"),
            patch.object(
                guard_module.subprocess, "run", side_effect=[_proc(0, "H1"), _proc(0, "")]
            ),
        ):
            assert guard_module._pr_create_would_publish(["gh", "pr", "create"]) is True

    def test_stale_local_ref_no_longer_ungates(self, guard_module):
        # Regression: after a remote branch is deleted (squash-merge auto-delete),
        # the LOCAL tracking ref lingers but ls-remote returns empty → must GATE,
        # NOT trust the stale ref. This is the fail-open the local-ref check had.
        with (
            patch.object(guard_module, "_current_branch", return_value="feat"),
            patch.object(
                guard_module.subprocess, "run", side_effect=[_proc(0, "H1"), _proc(0, "")]
            ) as run,
        ):
            assert guard_module._pr_create_would_publish(["gh", "pr", "create"]) is True
        # Proves it went to the network (ls-remote), not a local remote-tracking ref.
        assert any("ls-remote" in " ".join(c.args[0]) for c in run.call_args_list)

    def test_remote_unreachable_gates(self, guard_module):
        # ls-remote fails (rc!=0: no network / auth) → cannot verify → gate.
        with (
            patch.object(guard_module, "_current_branch", return_value="feat"),
            patch.object(
                guard_module.subprocess, "run", side_effect=[_proc(0, "H1"), _proc(2, "")]
            ),
        ):
            assert guard_module._pr_create_would_publish(["gh", "pr", "create"]) is True

    def test_namespaced_ref_mismatch_gates(self, guard_module):
        # ls-remote pattern-matches tail components: querying short name "feat"
        # can return `refs/heads/ws8/feat` (a DIFFERENT branch). That line's ref
        # path != refs/heads/feat, so it must NOT be accepted → gate (no under-block).
        with (
            patch.object(guard_module, "_current_branch", return_value="feat"),
            patch.object(
                guard_module.subprocess,
                "run",
                side_effect=[_proc(0, "H1"), _proc(0, "aaa111\trefs/heads/ws8/feat")],
            ),
        ):
            assert guard_module._pr_create_would_publish(["gh", "pr", "create"]) is True

    def test_exact_ref_among_multiple_lines_used(self, guard_module):
        # Several lines returned; only the exact refs/heads/<branch> line is used.
        with (
            patch.object(guard_module, "_current_branch", return_value="feat"),
            patch.object(
                guard_module.subprocess,
                "run",
                side_effect=[
                    _proc(0, "bbb222\n"),
                    _proc(0, "aaa111\trefs/heads/ws8/feat\nbbb222\trefs/heads/feat"),
                ],
            ),
        ):
            # HEAD == the EXACT branch's remote tip (bbb222), not aaa111 → ungate.
            assert guard_module._pr_create_would_publish(["gh", "pr", "create"]) is False

    def test_head_is_remote_tip_ungated(self, guard_module):
        # current branch tip (HEAD) == remote tip → nothing to push.
        with (
            patch.object(guard_module, "_current_branch", return_value="feat"),
            patch.object(
                guard_module.subprocess,
                "run",
                side_effect=[_proc(0, "abc123\n"), _proc(0, "abc123\trefs/heads/feat")],
            ),
        ):
            assert guard_module._pr_create_would_publish(["gh", "pr", "create"]) is False

    def test_head_contained_but_not_tip_ungated(self, guard_module):
        # HEAD differs from remote tip but is an ancestor of it (rc=0) → nothing to push.
        with (
            patch.object(guard_module, "_current_branch", return_value="feat"),
            patch.object(
                guard_module.subprocess,
                "run",
                side_effect=[_proc(0, "abc123"), _proc(0, "def456\trefs/heads/feat"), _rc(0)],
            ),
        ):
            assert guard_module._pr_create_would_publish(["gh", "pr", "create"]) is False

    def test_head_ahead_of_remote_gates(self, guard_module):
        # HEAD differs and is NOT an ancestor (rc=1) → unpushed commits → gate.
        with (
            patch.object(guard_module, "_current_branch", return_value="feat"),
            patch.object(
                guard_module.subprocess,
                "run",
                side_effect=[_proc(0, "abc999"), _proc(0, "def456\trefs/heads/feat"), _rc(1)],
            ),
        ):
            assert guard_module._pr_create_would_publish(["gh", "pr", "create"]) is True

    def test_subprocess_error_fails_safe(self, guard_module):
        with (
            patch.object(guard_module, "_current_branch", return_value="feat"),
            patch.object(guard_module.subprocess, "run", side_effect=OSError("boom")),
        ):
            assert guard_module._pr_create_would_publish(["gh", "pr", "create"]) is True

    def test_timeout_fails_safe(self, guard_module):
        with (
            patch.object(guard_module, "_current_branch", return_value="feat"),
            patch.object(
                guard_module.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd="git", timeout=10),
            ),
        ):
            assert guard_module._pr_create_would_publish(["gh", "pr", "create"]) is True


# ── _remote_branch_sha (pr-create gate) ─────────────────────────────


class TestRemoteBranchSha:
    """_remote_branch_sha queries the LIVE remote (git ls-remote) and returns the
    tip sha for EXACTLY refs/heads/<branch>, else None (fail-safe). Used by the
    pr-create gate."""

    def test_exact_ref_returns_sha(self, guard_module):
        with patch.object(
            guard_module.subprocess, "run", return_value=_proc(0, "abc123\trefs/heads/feat")
        ):
            assert guard_module._remote_branch_sha("origin", "feat") == "abc123"

    def test_namespaced_ref_not_matched(self, guard_module):
        # querying "feat" can tail-match refs/heads/ws8/feat — must NOT accept it.
        with patch.object(
            guard_module.subprocess, "run", return_value=_proc(0, "aaa111\trefs/heads/ws8/feat")
        ):
            assert guard_module._remote_branch_sha("origin", "feat") is None

    def test_exact_line_among_many_used(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            return_value=_proc(0, "aaa\trefs/heads/ws8/feat\nbbb\trefs/heads/feat"),
        ):
            assert guard_module._remote_branch_sha("origin", "feat") == "bbb"

    def test_absent_returns_none(self, guard_module):
        with patch.object(guard_module.subprocess, "run", return_value=_proc(0, "")):
            assert guard_module._remote_branch_sha("origin", "feat") is None

    def test_rc_nonzero_returns_none(self, guard_module):
        with patch.object(guard_module.subprocess, "run", return_value=_proc(2, "")):
            assert guard_module._remote_branch_sha("origin", "feat") is None

    def test_timeout_returns_none(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd="git", timeout=10),
        ):
            assert guard_module._remote_branch_sha("origin", "feat") is None

    def test_oserror_returns_none(self, guard_module):
        with patch.object(guard_module.subprocess, "run", side_effect=OSError("boom")):
            assert guard_module._remote_branch_sha("origin", "feat") is None

    def test_cwd_passed_as_dash_C(self, guard_module):
        with patch.object(guard_module.subprocess, "run", return_value=_proc(0, "")) as run:
            guard_module._remote_branch_sha("origin", "feat", cwd="/wt")
        argv = run.call_args_list[0].args[0]
        assert argv[:3] == ["git", "-C", "/wt"]
        assert "ls-remote" in argv

    def test_no_cwd_omits_dash_C(self, guard_module):
        with patch.object(guard_module.subprocess, "run", return_value=_proc(0, "")) as run:
            guard_module._remote_branch_sha("origin", "feat")
        argv = run.call_args_list[0].args[0]
        assert argv[0] == "git" and argv[1] == "ls-remote"


class TestPushPositionals:
    """_push_positionals extracts [remote, refspec, ...] from a quote-stripped push
    argv, correctly skipping no-value flags (-u/--set-upstream — which do NOT eat
    the next token) and value flags (-o <v>). Empty for a non-push / bare push."""

    def test_bare_push(self, guard_module):
        assert guard_module._push_positionals(["git", "push"]) == []

    def test_remote_only(self, guard_module):
        assert guard_module._push_positionals(["git", "push", "origin"]) == ["origin"]

    def test_remote_and_branch(self, guard_module):
        assert guard_module._push_positionals(["git", "push", "origin", "feat"]) == ["origin", "feat"]

    def test_set_upstream_does_not_eat_remote(self, guard_module):
        # Regression for the naive-split bug: -u / --set-upstream take NO separate
        # token, so 'origin' must remain a positional (not be consumed as a value).
        assert guard_module._push_positionals(["git", "push", "-u", "origin", "feat"]) == [
            "origin",
            "feat",
        ]
        assert guard_module._push_positionals(
            ["git", "push", "--set-upstream", "origin", "feat"]
        ) == ["origin", "feat"]

    def test_value_flag_skips_its_value(self, guard_module):
        assert guard_module._push_positionals(
            ["git", "push", "-o", "ci.skip", "origin", "feat"]
        ) == ["origin", "feat"]

    def test_global_dash_c_skipped(self, guard_module):
        assert guard_module._push_positionals(
            ["git", "-C", "/wt", "push", "origin", "feat"]
        ) == ["origin", "feat"]

    def test_plus_refspec_excluded(self, guard_module):
        # +feat is force shorthand → skipped (force is handled in a separate arm).
        assert guard_module._push_positionals(["git", "push", "origin", "+feat"]) == ["origin"]

    def test_not_a_push(self, guard_module):
        assert guard_module._push_positionals(["git", "commit", "-m", "x"]) == []


class TestPushConfigIsSimple:
    """The full offline predicate retained from origin/main."""

    def test_all_unset_is_simple(self, guard_module):
        with patch.object(guard_module.subprocess, "run", side_effect=_config_run({})):
            assert guard_module._push_config_is_simple("origin") is True

    def test_custom_push_refspec_not_simple(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"remote.origin.push": (0, "HEAD:main")}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    def test_push_default_simple_ok(self, guard_module):
        with patch.object(
            guard_module.subprocess, "run", side_effect=_config_run({"push.default": (0, "simple")})
        ):
            assert guard_module._push_config_is_simple("origin") is True

    def test_push_default_current_ok(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"push.default": (0, "current")}),
        ):
            assert guard_module._push_config_is_simple("origin") is True

    def test_push_default_matching_not_simple(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"push.default": (0, "matching")}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    def test_push_default_upstream_not_simple(self, guard_module):
        # Upstream pushes can target a differently named branch (for example
        # feat/x -> origin/main).
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"push.default": (0, "upstream")}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    def test_push_default_tracking_not_simple(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"push.default": (0, "tracking")}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    def test_recurse_submodules_on_demand_not_simple(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"push.recurseSubmodules": (0, "on-demand")}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    def test_empty_recurse_is_safe(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"push.recurseSubmodules": (0, "")}),
        ):
            assert guard_module._push_config_is_simple("origin") is True

    def test_recurse_submodules_check_ok(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"push.recurseSubmodules": (0, "check")}),
        ):
            assert guard_module._push_config_is_simple("origin") is True

    def test_recurse_submodules_false_ok(self, guard_module):
        # `false` is git-equivalent to `no` → safe (was wrongly rejected before).
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"push.recurseSubmodules": (0, "false")}),
        ):
            assert guard_module._push_config_is_simple("origin") is True

    def test_push_default_case_insensitive(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"push.default": (0, "Matching")}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    def test_mirror_true_not_simple(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"remote.origin.mirror": (0, "true")}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    def test_submodule_recurse_true_not_simple(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"submodule.recurse": (0, "true")}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    def test_config_read_error_fails_closed(self, guard_module):
        # rc 128 (bad config) with empty stdout must NOT be read as "unset".
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"remote.origin.push": (128, "")}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    def test_none_remote_not_simple(self, guard_module):
        with patch.object(guard_module.subprocess, "run", side_effect=AssertionError):
            assert guard_module._push_config_is_simple(None) is False

    def test_exception_fails_closed(self, guard_module):
        with patch.object(guard_module.subprocess, "run", side_effect=OSError("boom")):
            assert guard_module._push_config_is_simple("origin") is False


class TestAdditionalPushConfigIsSimpleCases:
    """Additional cases for the full push-config gate."""

    def test_all_unset_is_simple(self, guard_module):
        with patch.object(guard_module.subprocess, "run", side_effect=_config_run({})):
            assert guard_module._push_config_is_simple("origin") is True

    @pytest.mark.parametrize("value", ["HEAD:main"])
    def test_custom_push_refspec_not_simple(self, guard_module, value):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"remote.origin.push": (0, value)}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    @pytest.mark.parametrize("key", ["remote.origin.push", "remote.origin.receivepack"])
    def test_empty_remote_values_match_offline_predicate(self, guard_module, key):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({key: (0, "")}),
        ):
            assert guard_module._push_config_is_simple("origin") is True
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({key: (0, "")}),
        ):
            assert guard_module._push_config_is_simple("origin") is True

    def test_mirror_true_not_simple(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"remote.origin.mirror": (0, "true")}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    def test_receivepack_set_not_simple(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"remote.origin.receivepack": (0, "/x/helper")}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    @pytest.mark.parametrize("value", ["on-demand", "only", "true"])
    def test_recurse_submodules_unsafe_not_simple(self, guard_module, value):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"push.recurseSubmodules": (0, value)}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    @pytest.mark.parametrize("value", ["no", "false", "off", "0", "check", ""])
    def test_recurse_submodules_safe_values_match_offline(self, guard_module, value):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"push.recurseSubmodules": (0, value)}),
        ):
            assert guard_module._push_config_is_simple("origin") is True
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"push.recurseSubmodules": (0, value)}),
        ):
            assert guard_module._push_config_is_simple("origin") is True

    def test_submodule_recurse_true_not_simple(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"submodule.recurse": (0, "true")}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    @pytest.mark.parametrize("value", ["true", "if-asked", ""])
    def test_gpg_sign_set_not_simple(self, guard_module, value):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"push.gpgSign": (0, value)}),
        ):
            assert guard_module._push_config_is_simple("origin") is False
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"push.gpgSign": (0, value)}),
        ):
            assert guard_module._push_config_is_simple("origin") is False

    @pytest.mark.parametrize("value", ["false", "no", "off", "0"])
    def test_gpg_sign_false_values_match_offline(self, guard_module, value):
        with patch.object(
            guard_module.subprocess, "run", side_effect=_config_run({"push.gpgSign": (0, value)})
        ):
            assert guard_module._push_config_is_simple("origin") is True
        with patch.object(
            guard_module.subprocess, "run", side_effect=_config_run({"push.gpgSign": (0, value)})
        ):
            assert guard_module._push_config_is_simple("origin") is True


class TestPushTargetsCurrentBranch:
    """The full config gate and local shape recognize plain current-branch pushes."""

    def _t(self, guard_module, cmd, cur):
        return guard_module._push_targets_current_branch(_push_seg(cmd), cur, "origin")

    # ── explicit `<remote> <cur>` → local shape and full config gate ──

    @pytest.fixture(autouse=True)
    def _full_config(self, guard_module):
        with patch.object(guard_module, "_push_config_is_simple", return_value=True):
            yield

    def test_explicit_current_branch_needs_full_config_gate(self, guard_module):
        with patch.object(guard_module, "_push_config_is_simple", return_value=False):
            assert self._t(guard_module, "git push origin feat", "feat") is False

    def test_explicit_current_branch(self, guard_module):
        assert self._t(guard_module, "git push origin feat", "feat") is True

    def test_set_upstream_current_branch(self, guard_module):
        assert self._t(guard_module, "git push -u origin feat", "feat") is True

    def test_safe_short_bundle_ok(self, guard_module):
        # -uv = --set-upstream --verbose (ref-neutral) with explicit current branch.
        assert self._t(guard_module, "git push -uv origin feat", "feat") is True

    def test_push_option_value_flag_ok(self, guard_module):
        assert self._t(guard_module, "git push -o ci.skip origin feat", "feat") is True

    def test_push_option_glued_ok(self, guard_module):
        assert self._t(guard_module, "git push -oci.skip origin feat", "feat") is True

    def test_different_named_branch_false(self, guard_module):
        # `git push -u origin other` while on feat → NOT a current-branch update.
        assert self._t(guard_module, "git push -u origin other", "feat") is False

    def test_colon_refspec_false(self, guard_module):
        assert self._t(guard_module, "git push origin feat:main", "feat") is False

    def test_delete_refspec_false(self, guard_module):
        assert self._t(guard_module, "git push origin :feat", "feat") is False

    # ── broadening / unknown / bundled-delete flags → False (allowlist rejects) ──

    def test_broadening_all_false(self, guard_module):
        assert self._t(guard_module, "git push --all origin", "feat") is False

    def test_broadening_tags_false(self, guard_module):
        assert self._t(guard_module, "git push --tags origin", "feat") is False

    def test_broadening_delete_flag_false(self, guard_module):
        assert self._t(guard_module, "git push --delete origin feat", "feat") is False

    def test_broadening_repo_flag_false(self, guard_module):
        assert self._t(guard_module, "git push --repo origin feat", "feat") is False

    def test_stdin_flag_false(self, guard_module):
        assert self._t(guard_module, "git push --stdin origin", "feat") is False

    def test_follow_tags_false(self, guard_module):
        assert self._t(guard_module, "git push --follow-tags origin", "feat") is False

    def test_receive_pack_flag_false(self, guard_module):
        # P1: --receive-pack/--exec select an EXECUTED program → not a plain re-push.
        assert self._t(guard_module, "git push --receive-pack=/x origin feat", "feat") is False
        assert self._t(guard_module, "git push --receive-pack /x origin feat", "feat") is False

    def test_exec_flag_false(self, guard_module):
        assert self._t(guard_module, "git push --exec=/x origin feat", "feat") is False

    def test_bundled_delete_false(self, guard_module):
        # -ud / -du / -qd all carry `d` (delete) → rejected by the short-letter scan.
        for cmd in ("git push -ud origin feat", "git push -du origin feat", "git push -qd origin feat"):
            assert self._t(guard_module, cmd, "feat") is False, cmd

    # ── bare / remote-only → gated on the full config predicate ──

    def test_bare_push_simple_config_true(self, guard_module):
        with patch.object(guard_module, "_push_config_is_simple", return_value=True):
            assert self._t(guard_module, "git push", "feat") is True

    def test_bare_push_nonsimple_config_false(self, guard_module):
        with patch.object(guard_module, "_push_config_is_simple", return_value=False):
            assert self._t(guard_module, "git push", "feat") is False

    def test_remote_only_uses_effective_remote(self, guard_module):
        # The config check keys on the caller-resolved `remote`, not positionals[0].
        with patch.object(guard_module, "_push_config_is_simple", return_value=True) as cfg:
            assert self._t(guard_module, "git push origin", "feat") is True
        assert cfg.call_args_list[0].args[0] == "origin"

    def test_detached_or_empty_false(self, guard_module):
        assert self._t(guard_module, "git push", "") is False
        assert self._t(guard_module, "git push", None) is False


class TestGetPushRemoteAndBranch:
    """_get_push_remote_and_branch resolves (remote, dst-branch) from the argv —
    fixing the naive-split bug where -u/--set-upstream ate the remote token."""

    def test_set_upstream_does_not_eat_remote(self, guard_module):
        # Regression: `git push -u origin feat` → remote=origin, branch=feat (NOT
        # the current branch via the eaten-remote bug).
        assert guard_module._get_push_remote_and_branch(_push_seg("git push -u origin feat")) == (
            "origin",
            "feat",
        )

    def test_refspec_dst(self, guard_module):
        assert guard_module._get_push_remote_and_branch(
            _push_seg("git push origin feat:main")
        ) == ("origin", "main")

    def test_bare_push_uses_current_branch(self, guard_module):
        with patch.object(guard_module, "_current_branch", return_value="feat"):
            assert guard_module._get_push_remote_and_branch(_push_seg("git push")) == (
                "upstream",
                "feat",
            )

    def test_remote_only_uses_current_branch(self, guard_module):
        with patch.object(guard_module, "_current_branch", return_value="feat"):
            assert guard_module._get_push_remote_and_branch(_push_seg("git push origin")) == (
                "origin",
                "feat",
            )

    def test_value_flag_not_mistaken_for_remote(self, guard_module):
        assert guard_module._get_push_remote_and_branch(
            _push_seg("git push -o ci.skip origin feat")
        ) == ("origin", "feat")

    def test_not_a_push_returns_none(self, guard_module):
        seg = next(iter(analyze("git commit -m x")))
        assert guard_module._get_push_remote_and_branch(seg) == (None, None)


class TestEffectivePushRemote:
    """_effective_push_remote follows git's real bare-push remote precedence:
    explicit --repo/positional > branch.<cur>.pushRemote > remote.pushDefault >
    @{upstream} remote > origin."""

    def test_explicit_positional_remote(self, guard_module):
        with patch.object(guard_module.subprocess, "run", side_effect=AssertionError):
            assert (
                guard_module._effective_push_remote(_push_seg("git push origin"), "feat") == "origin"
            )

    def test_explicit_repo_flag(self, guard_module):
        with patch.object(guard_module.subprocess, "run", side_effect=AssertionError):
            assert (
                guard_module._effective_push_remote(_push_seg("git push --repo fork"), "feat")
                == "fork"
            )

    def test_bare_uses_push_remote(self, guard_module):
        # Regression (round-4 BLOCKER): triangular fork workflow — bare push goes to
        # branch.<cur>.pushRemote, NOT the @{upstream} remote.
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"branch.feat.pushRemote": (0, "fork")}),
        ):
            assert guard_module._effective_push_remote(_push_seg("git push"), "feat") == "fork"

    def test_bare_uses_push_default(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"remote.pushDefault": (0, "fork")}),
        ):
            assert guard_module._effective_push_remote(_push_seg("git push"), "feat") == "fork"

    def test_bare_falls_back_to_upstream(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            side_effect=_config_run({"@{upstream}": (0, "up/feat")}),
        ):
            assert guard_module._effective_push_remote(_push_seg("git push"), "feat") == "up"

    def test_bare_defaults_to_origin(self, guard_module):
        with patch.object(guard_module.subprocess, "run", side_effect=_config_run({})):
            assert guard_module._effective_push_remote(_push_seg("git push"), "feat") == "origin"


# ── _check_pr_review_findings tests ─────────────────────────────────


class TestCheckPrReviewFindings:
    """Unit tests for _check_pr_review_findings()."""

    def _make_gh_output(self, comments: list[tuple[str, str, str]]) -> str:
        """Build mock ``gh api --paginate --jq '.[] | {…}'`` output: one compact
        JSON object per line (JSONL), matching the per-element jq the code now
        uses. An empty list yields "" (gh emits nothing for zero comments)."""
        return "\n".join(
            json.dumps({"login": login, "type": utype, "body": body})
            for login, utype, body in comments
        )

    def test_no_comments_allows_merge(self, guard_module):
        """No review comments at all → fail-open (quota exhausted case)."""
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout="",
                stderr="",
            )
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert not should_block
        assert msg == ""

    def test_paginated_multiline_findings_parsed_and_blocked(self, guard_module):
        """Regression: issues/N/comments must be fetched with --paginate and
        parsed as per-line JSONL.

        Without --paginate a [P1]/ERROR beyond the first REST page (30 comments)
        was silently dropped and the merge — this scan runs on the live merge
        path with strict=False — sailed through; the old whole-body json.loads
        also choked on the JSONL that --paginate emits (→ _scan_unreadable →
        fail-open). Feed a multi-line JSONL response whose most-recent comment
        carries an ERROR and assert the gate blocks AND that --paginate is
        actually requested.
        """
        output = self._make_gh_output(
            [
                ("chatgpt-codex-connector[bot]", "Bot", "## Structural Review\n\nEarlier note."),
                ("chatgpt-codex-connector[bot]", "Bot", "### ERROR — raw SQL in production code"),
            ]
        )
        assert "\n" in output  # guard: genuinely multi-line JSONL, not a single array blob
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=output, stderr="",
            )
            should_block, _ = guard_module._check_pr_review_findings("100")
            gh_argv = mock_run.call_args.args[0]
        assert should_block
        # Paged fetch requests explicit query params (per_page/page), not --paginate.
        assert "per_page=100" in gh_argv
        assert "page=1" in gh_argv

    def test_clean_review_allows_merge(self, guard_module):
        """Review comment with CLEAN verdict → allow."""
        output = self._make_gh_output(
            [
                (
                    "chatgpt-codex-connector[bot]",
                    "Bot",
                    "## Structural Review\n\nNo issues.\n\n## PII / Secrets / Wording scan: **CLEAN**",
                ),
            ]
        )
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=output,
                stderr="",
            )
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert not should_block

    def test_error_finding_blocks_merge(self, guard_module):
        """Review with ### ERROR blocks merge."""
        output = self._make_gh_output(
            [
                (
                    "chatgpt-codex-connector[bot]",
                    "Bot",
                    "## Structural Review\n\n### ERROR — Raw SQL in production code\n\n"
                    "`src/genesis/foo.py` uses raw SQL.\n\n"
                    "## PII scan: not performed",
                ),
            ]
        )
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=output,
                stderr="",
            )
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert should_block
        assert "findings override" in msg

    def test_p1_finding_blocks_merge(self, guard_module):
        """Review with [P1] marker blocks merge."""
        output = self._make_gh_output(
            [
                (
                    "chatgpt-codex-connector[bot]",
                    "Bot",
                    "[P1] Logic bug: session_id always None\n[P2] Missing docstring on helper",
                ),
            ]
        )
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=output,
                stderr="",
            )
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert should_block

    def test_hard_block_blocks_merge(self, guard_module):
        """Review with HARD BLOCK blocks merge."""
        output = self._make_gh_output(
            [
                (
                    "chatgpt-codex-connector[bot]",
                    "Bot",
                    "### 🔴 HARD BLOCK\n\nPrivate IP found in config file.",
                ),
            ]
        )
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=output,
                stderr="",
            )
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert should_block

    def test_warning_only_allows_merge(self, guard_module):
        """Review with only WARNINGs (no ERRORs) → allow."""
        output = self._make_gh_output(
            [
                (
                    "chatgpt-codex-connector[bot]",
                    "Bot",
                    "## Structural Review\n\n### WARNING — Missing test coverage\n\n"
                    "No test for new function.\n\n"
                    "## PII / Secrets / Wording scan: **CLEAN**",
                ),
            ]
        )
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=output,
                stderr="",
            )
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert not should_block

    def test_force_override_allows_merge(self, guard_module):
        """Force override skips the check entirely."""
        should_block, msg = guard_module._check_pr_review_findings("100", force=True)
        assert not should_block

    def test_api_error_fails_closed(self, guard_module):
        """gh api returning error → fail-CLOSED (block; unreadable scan, PR #1434)."""
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr="API error",
            )
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert should_block
        assert "UNREADABLE" in msg

    def test_api_timeout_fails_closed(self, guard_module):
        """gh api timeout → fail-CLOSED (block; unreadable scan, PR #1434)."""
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.side_effect = subprocess.TimeoutExpired(cmd="gh", timeout=15)
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert should_block
        assert "UNREADABLE" in msg

    def test_newer_clean_review_overrides_old_error(self, guard_module):
        """When latest bot comment is clean, old ERROR is considered resolved."""
        output = self._make_gh_output(
            [
                (
                    "chatgpt-codex-connector[bot]",
                    "Bot",
                    "## Structural Review\n\n### ERROR — Raw SQL\n\nFix needed.",
                ),
                (
                    "chatgpt-codex-connector[bot]",
                    "Bot",
                    "## Structural Review\n\nPASS — no issues.\n\n"
                    "## PII / Secrets / Wording scan: **CLEAN**\n\nVERDICT: PASS",
                ),
            ]
        )
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=output,
                stderr="",
            )
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert not should_block

    def test_human_comments_ignored(self, guard_module):
        """Human comments with 'ERROR' in text are not checked."""
        output = self._make_gh_output(
            [
                ("octocat", "User", "### ERROR — I think this is wrong\n\nJust my opinion."),
            ]
        )
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=output,
                stderr="",
            )
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert not should_block

    def test_codex_quota_message_not_treated_as_review(self, guard_module):
        """Codex quota-exhausted message without findings → not a review."""
        output = self._make_gh_output(
            [
                (
                    "chatgpt-codex-connector[bot]",
                    "Bot",
                    "You have reached your Codex usage limits for code reviews. "
                    "You can see your limits in the Codex usage dashboard.",
                ),
            ]
        )
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=output,
                stderr="",
            )
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert not should_block

    def test_error_in_clean_comment_does_not_block(self, guard_module):
        """Comment mentions ERROR category but scan is CLEAN → no block."""
        output = self._make_gh_output(
            [
                (
                    "chatgpt-codex-connector[bot]",
                    "Bot",
                    "**Structural review:** No ERRORs found.\n\n"
                    "## PII / Secrets / Wording scan: **CLEAN**",
                ),
            ]
        )
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=output,
                stderr="",
            )
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert not should_block

    def test_error_plus_incidental_clean_phrase_blocks(self, guard_module):
        """A real ERROR heading with incidental prose should still block."""
        output = self._make_gh_output(
            [
                (
                    "chatgpt-codex-connector[bot]",
                    "Bot",
                    "### ERROR — hardcoded credential\n\nUse env vars.\n\n"
                    "No issues found in the formatting section.",
                ),
            ]
        )
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=output,
                stderr="",
            )
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert should_block

    def test_null_body_fails_open(self, guard_module):
        """GitHub API returning body: null should not crash."""
        # JSONL (one object per line) to match the per-element --jq the code uses;
        # body: null must coerce to "" rather than crash.
        output = json.dumps(
            {"login": "chatgpt-codex-connector[bot]", "type": "Bot", "body": None}
        )
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=output,
                stderr="",
            )
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert not should_block

    def test_p2_only_allows_merge(self, guard_module):
        """Review with only [P2] markers → allow."""
        output = self._make_gh_output(
            [
                (
                    "chatgpt-codex-connector[bot]",
                    "Bot",
                    "[P2] Missing docstring\n[P2] Inline import",
                ),
            ]
        )
        with patch.object(guard_module.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=output,
                stderr="",
            )
            should_block, msg = guard_module._check_pr_review_findings("100")
        assert not should_block


# ── Integration: full hook invocation ────────────────────────────────


class TestMergeGateIntegration:
    """Test the full hook via subprocess invocation."""

    def test_non_merge_command_passes_through(self):
        """Regular bash commands are not affected by merge gate."""
        result = _run_guard("ls -la")
        assert result.returncode == 0

    def test_merge_without_admin_blocked(self):
        """gh pr merge without --admin is always blocked."""
        result = _run_guard("gh pr merge 100 --squash")
        assert result.returncode == 2
        assert "--admin" in result.stderr

    def test_sqlite3_write_blocked(self):
        """sqlite3 with write operations is hard blocked."""
        result = _run_guard('sqlite3 genesis.db "DELETE FROM knowledge_units"')
        assert result.returncode == 2
        assert "sqlite3" in result.stderr.lower() or "database" in result.stderr.lower()

    def test_sqlite3_read_allowed(self):
        """sqlite3 with SELECT is allowed."""
        result = _run_guard('sqlite3 genesis.db "SELECT COUNT(*) FROM observations"')
        assert result.returncode == 0

    def test_git_commit_no_verify_blocked(self):
        """git commit --no-verify is hard blocked."""
        result = _run_guard('git commit --no-verify -m "bypass"')
        assert result.returncode == 2
        assert "no-verify" in result.stderr.lower()

    def test_kill_command_warns(self):
        """kill command produces a soft warning (exit 0)."""
        result = _run_guard("kill -9 12345")
        assert result.returncode == 0
        assert "kill" in result.stderr.lower() or "process" in result.stderr.lower()

    def test_git_config_write_warns(self):
        """git config set produces a soft warning."""
        result = _run_guard("git config core.hooksPath /tmp/evil")
        assert result.returncode == 0
        assert "config" in result.stderr.lower()

    def test_git_config_read_silent(self):
        """git config --get does not warn."""
        result = _run_guard("git config --get user.name")
        assert result.returncode == 0
        assert result.stderr.strip() == ""


# ── _check_inline_review_findings tests ──────────────────────────────

# CodeRabbit severity headers, copied VERBATIM from live PRs rather than written
# from memory — the format is what the matcher keys on, so a paraphrase would
# test the paraphrase. Sources: PR #1615 and #1621 (Major), PR #1603 (Minor).
_CR_MAJOR_BODY = (
    "_🔒 Security & Privacy_ | _🟠 Major_ | _🏗️ Heavy lift_\n\n"
    "**Track unresolved reparsing prefixes through wrapper chains.**\n\n"
    "Line 339 only checks the first raw word."
)
_CR_MINOR_BODY = (
    "_🎯 Functional Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n"
    "**Prefer an explicit tie-break.**\n\nDetails here."
)
_CR_CRITICAL_BODY = (
    "_🗄️ Data Integrity_ | _🔴 Critical_ | _🏗️ Heavy lift_\n\n"
    "**Data loss on concurrent write.**\n\nDetails here."
)
# The parse trap, observed live: the header is NOT always three fields. This one
# omits the severity entirely, so a POSITIONAL regex reads the effort field as
# the severity and reports "Heavy lift" as a blocking level.
_CR_NO_SEVERITY_BODY = (
    "_📐 Maintainability_ | _🏗️ Heavy lift_\n\n**Consider extracting a helper.**"
)

_P1_BODY = (
    "**<sub><sub>![P1 Badge](https://img.shields.io/badge/P1-red)"
    "</sub></sub>  Make queue claim atomic across concurrent pollers**"
    "\n\nDetails here."
)
_P2_BODY = (
    "**<sub><sub>![P2 Badge](https://img.shields.io/badge/P2-yellow)"
    "</sub></sub>  Preserve multi-word ledger keys for entity lookup**"
    "\n\nDetails here."
)


class TestCheckInlineReviewFindings:
    """Inline (pulls/N/comments) findings: P1 blocks, P2 warns.

    Codex posts findings ONLY on this endpoint; the review body is
    boilerplate — 173 findings passed the gate unseen before this
    (2026-07-10 audit)."""

    # Every path this class anchors a finding on. Pinned as IN the PR's diff
    # by the autouse fixture below.
    #
    # THE LANE THIS LIST IMPLIES IS LOAD-BEARING, so it is declared rather than
    # inherited. These tests assert the SCORE ARITHMETIC (two P2s = 1.0 blocks),
    # which is only true at the critical threshold — and until the lane stopped
    # consulting `_scope_tag`, this class reached `critical` BY ACCIDENT, because
    # `src/genesis/router.py` matched the `*route*` name glob. That glob is gone
    # (it also claimed the LLM router and the reflection output router), so the
    # critical lane is now asserted on purpose via a migration path. Without this
    # line the class silently drops to `standard` and the scoring tests stop
    # testing what they name.
    _FINDING_PATHS = [
        "src/genesis/db/migrations/0001_lane_anchor.py",
        "src/benign.py",
        "src/genesis/foo.py",
        "src/genesis/a.py",
        "src/genesis/router.py",
        "CHANGELOG.md",
        "README.md",
        "NOTES.md",
        "AGENTS.md",
        "LICENSE",
        "LICENSE.txt",
        "README.txt",
        "guide.rst",
        "docs/CURRENT.md",
        "docs/architecture/x.md",
        "docs/conf.py",
        "docs/conf.py\n",
        "docs/build.rs",
        "docs/config.yaml",
        "docs/notebook.ipynb",
        "docs/init.sql",
        "docs/Script.java",
        "docs/deploy.ps1",
        "docs/Makefile",
        "docs/requirements.txt",
        "docs/constraints.txt",
        "docs/CMakeLists.txt",
        "docs/meson_options.txt",
        "docs/guide.txt",
        "docs/README.txt",
        "docs/guide\x7f.md",
        "docs/guide\x85.md",
        "docs/guide\x9f.md",
        # changelog.d/ — the fragment directory this branch introduces. Both are
        # required here, and for different reasons: without the .md entry the
        # not-block test passes through the OFF-DIFF lane and proves nothing about
        # the documentation exemption it exists to pin, and without the .py entry
        # the still-blocks test simply fails.
        "changelog.d/20260904210000-fixed-thing.md",
        "changelog.d/generate.py",
    ]

    @pytest.fixture(autouse=True)
    def _findings_are_in_diff(self, monkeypatch):
        """Pin this class's finding paths as IN the PR's changed-file set.

        This class tests severity parsing, engagement, and the doc-path lever —
        all semantics of findings on files the PR touches. Diff SCOPING is
        ``TestDiffScopedInlineFindings``' subject (issue #1728); without this
        fixture its arrival would divert these cases to the off-diff lane and
        they would test nothing they name. A new test anchoring a finding on a
        new path adds it to ``_FINDING_PATHS``. A miss fails loudly ONLY in a
        test that asserts a block or a lane marker — the off-diff lane also
        yields ``not block``, so a bare not-block assertion passes vacuously on
        an unlisted path. That is why every not-block doc-path test below ALSO
        asserts its doc-lane marker in stderr."""
        monkeypatch.setenv(
            "_TEST_GH_PR_FILES",
            "\n".join(
                json.dumps({"filename": p, "previous_filename": None})
                for p in self._FINDING_PATHS
            ),
        )

    def _mock(self, guard_module, comments, rc=0):
        # gh api --paginate with a per-element jq filter emits one
        # compact JSON object per line across ALL result pages.
        return patch.object(
            guard_module.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                args=[],
                returncode=rc,
                stdout="\n".join(json.dumps(c) for c in comments),
                stderr="",
            ),
        )

    def _codex(self, cid, body, reply_to=None, path=None):
        d = {
            "id": cid,
            "reply_to": reply_to,
            "login": "chatgpt-codex-connector[bot]",
            "type": "Bot",
            "body": body,
        }
        if path is not None:
            d["path"] = path
        return d

    def _coderabbit(self, cid, body, reply_to=None, path=None):
        d = {
            "id": cid,
            "reply_to": reply_to,
            "login": "coderabbitai[bot]",
            "type": "Bot",
            "body": body,
        }
        if path is not None:
            d["path"] = path
        return d

    # ── CodeRabbit findings, which the gate read and then silently dropped ──
    #
    # The failure was never at the fetch or author layer, and locating it wrongly
    # sends the fix to the wrong place. MEASURED on live PR #1615: the comment has
    # `user.type == "Bot"`, so it PASSES the permissive author filter, is fetched,
    # and is iterated in the same loop as the Codex findings. It then reaches
    # `if P1 / elif P2`, matches neither, falls out with no `else`, and scores 0.
    # Read, then dropped — and `inline-findings: ok` on a PR carrying a Major
    # reads exactly like `inline-findings: ok` on a clean one.

    def test_coderabbit_major_blocks(self, guard_module):
        """The KNOWN POSITIVE, verbatim from live PR #1615.

        This case is the acceptance bar for the whole matcher: a matcher that
        finds nothing is indistinguishable from one that looks at nothing, so a
        real finding must be shown to be caught before any negative result here
        is trusted.
        """
        with self._mock(guard_module, [self._coderabbit(1, _CR_MAJOR_BODY)]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block, "a Security & Privacy Major was read and then dropped"
        assert "Track unresolved reparsing prefixes" in msg

    # ── Quoted content is not a finding, and an answered finding is not news ──

    _CR_QUOTED_RULE_BODY = (
        "_📐 Maintainability & Code Quality_ | _🟡 Minor_ | _⚡ Quick win_\n"
        "\n"
        "**Reword the section header**\n"
        "\n"
        "```suggestion\n"
        "## Review severities\n"
        "\n"
        "---\n"
        "\n"
        "_Security & Privacy_ | _🟠 Major_\n"
        "```\n"
    )

    def test_a_rule_inside_a_fence_does_not_manufacture_a_major(self, guard_module):
        """A MINOR finding must not block because its SUGGESTION quotes markdown.

        MEASURED before the fix: the splitter cut on the rule inside the fenced
        suggestion, the fragment after it read as a header naming Major, and one
        non-blocking finding became a blocking one — titled with the severity
        header, since there is no real title inside quoted code. That is the same
        precision failure this feature exists to remove, one level down, and poor
        precision is what trains reflexive overrides (issue #1642).
        """
        with self._mock(guard_module, [self._coderabbit(1, self._CR_QUOTED_RULE_BODY)]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert not block, f"quoted markdown blocked the merge: {msg}"
        assert "Major" not in msg or "Reword" in msg

    def test_a_real_bundled_major_after_a_minor_still_blocks(self, guard_module):
        """The control that makes the test above mean something.

        Fence-awareness must not be bought by giving up the split: CodeRabbit
        genuinely bundles findings behind a rule, and a Major hidden after a Minor
        disappearing entirely is the bug the splitter was added for.
        """
        bundled = (
            "_🎯 Functional Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n"
            "**Rename the variable**\n\nSome prose.\n\n"
            "---\n\n"
            "_🔒 Security & Privacy_ | _🟠 Major_ | _🏗️ Heavy lift_\n\n"
            "**Unbounded read on the hot path**\n"
        )
        with self._mock(guard_module, [self._coderabbit(1, bundled)]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block, "a real bundled Major must still be found"
        assert "Unbounded read on the hot path" in msg

    def test_a_rule_inside_details_does_not_manufacture_a_major(self, guard_module):
        """`<details>` carries collapsed tool output — also not finding content."""
        body = (
            "_🎯 Functional Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n"
            "**A real title**\n\n"
            "<details>\n<summary>static analysis</summary>\n\n"
            "---\n\n"
            "_Security & Privacy_ | _🟠 Major_\n"
            "</details>\n"
        )
        with self._mock(guard_module, [self._coderabbit(1, body)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block

    def test_maintainer_reply_silences_a_minor_advisory(self, guard_module, capsys):
        """Engagement must apply to EVERY CodeRabbit severity, not just blocking ones.

        The check used to sit inside the blocking branch, so a Minor a maintainer
        had consciously answered was re-listed on every single run. Nothing about
        that is harmless: an advisory list that never shrinks is how a genuinely
        unresolved finding gets buried in it.
        """
        # CONTROL FIRST: unanswered, the Minor IS listed as an advisory. Without
        # this the test below would pass on a gate that never mentions Minors at all.
        # The advisory list is SURFACED on stderr, not returned — a non-blocking
        # verdict returns an empty message, so asserting on the return value alone
        # would pass no matter what the gate did.
        with self._mock(guard_module, [self._coderabbit(1, _CR_MINOR_BODY)]):
            guard_module._check_inline_review_findings("100")
        before = capsys.readouterr().err
        assert "Prefer an explicit tie-break" in before, before

        replied = [
            self._coderabbit(1, _CR_MINOR_BODY),
            {
                "id": 2,
                "reply_to": 1,
                "login": "a-maintainer",
                "type": "User",
                "assoc": "OWNER",
                "body": "thanks — accepted, documented in the PR body",
            },
        ]
        with self._mock(guard_module, replied):
            block, _ = guard_module._check_inline_review_findings("100")
        after = capsys.readouterr().err
        assert not block
        assert "Prefer an explicit tie-break" not in after, (
            f"an answered Minor was reported again: {after}"
        )

    def test_a_reply_that_accepts_a_major_does_not_clear_it(self, guard_module):
        """#4933: on a floor finding, only a verified fix or the sigil clears."""
        with self._mock(guard_module, [self._coderabbit(1, _CR_MAJOR_BODY)]):
            unanswered, _ = guard_module._check_inline_review_findings("100")
        assert unanswered, "control: an unanswered Major must block"
        answered = [
            self._coderabbit(1, _CR_MAJOR_BODY, path="src/benign.py"),
            {
                "id": 2,
                "reply_to": 1,
                "login": "a-maintainer",
                "type": "User",
                "assoc": "OWNER",
                "body": "accepted, documented in the PR body",
            },
        ]
        with self._mock(guard_module, answered):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block
        assert "finding 1 (src/benign.py): no reply has a line starting 'Fixed in <sha>'" in msg

    def test_coderabbit_critical_blocks(self, guard_module):
        with self._mock(guard_module, [self._coderabbit(1, _CR_CRITICAL_BODY)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block

    def test_coderabbit_minor_does_not_block(self, guard_module):
        """Scoring policy: Critical and Major score 1.0, EVERY other level 0.

        Minor is by far the most common level observed (73 of 104 findings), so
        blocking on it would train reflexive overrides — which is worse than not
        gating at all.
        """
        with self._mock(guard_module, [self._coderabbit(1, _CR_MINOR_BODY)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block

    def test_coderabbit_absent_severity_field_does_not_block(self, guard_module):
        """The parse trap, observed live: the header is not always three fields.

        A POSITIONAL regex reads the effort field as the severity here and would
        report "Heavy lift" as a blocking level. Matching the severity WORD inside
        its own delimited span is what makes this case fall through correctly.
        """
        with self._mock(guard_module, [self._coderabbit(1, _CR_NO_SEVERITY_BODY)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block

    def test_coderabbit_major_on_doc_path_does_not_block(self, guard_module, capsys):
        """Same doc-path treatment the Codex path already gets.

        Without this the two reviewers are inconsistent: a finding on CHANGELOG.md
        would block from one and not the other, for no stated reason.

        The lane marker is asserted, not just the not-block: the OFF-DIFF lane
        also yields ``not block``, so on its own ``assert not block`` would pass
        whether the doc exemption fired or the path merely fell out of
        ``_FINDING_PATHS``. The conftest lock catches that too; this assertion
        states which lane the test is actually about.
        """
        with self._mock(
            guard_module, [self._coderabbit(1, _CR_MAJOR_BODY, path="CHANGELOG.md")]
        ):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        assert "[doc CodeRabbit Critical/Major]" in capsys.readouterr().err

    # ── the body is a CODE-BEARING document, so the severity read is anchored ──
    #
    # A review comment quotes the diff and embeds ```suggestion``` blocks, and `_`
    # is at once CodeRabbit's severity delimiter, markdown emphasis, AND the
    # snake_case separator. A body-wide search for a `_`-delimited severity word
    # therefore matches ordinary source: MEASURED at 152 such tokens in this repo,
    # including this feature's own `_CR_MAJOR_BODY` fixture. Each case below is a
    # real shape from that measurement, and each one BLOCKED before the read was
    # anchored to the header line — a *Minor* finding reported as "Critical/Major".

    @pytest.mark.parametrize(
        "quoted,label",
        [
            ("```suggestion\nMAX_CRITICAL_ERRORS = 5\n```", "a constant in a suggestion"),
            ("```python\ndef is_major_bump(x):\n    ...\n```", "a snake_case function"),
            ("This is a _major_ readability win.", "italic prose"),
            ("This is _not critical_ but worth noting.", "a NEGATION"),
            ("See `runtime_critical_path.py` for context.", "a file path"),
            ("The constant `_CR_MAJOR_BODY` is the fixture.", "this feature's own fixture"),
        ],
    )
    def test_coderabbit_minor_quoting_severity_word_does_not_block(
        self, guard_module, quoted, label
    ):
        """A Minor finding whose BODY quotes a severity word must not block."""
        body = f"_🟡 Minor_ | _⚡ Quick win_\n\n**A trivial nit.**\n\n{quoted}"
        assert guard_module._cr_severity(body)[0] == "minor", label
        with self._mock(guard_module, [self._coderabbit(1, body)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block, f"{label} in the body was read as the severity"

    # ── one COMMENT is not one FINDING ────────────────────────────────────
    #
    # CodeRabbit bundles several findings into a single inline comment,
    # separated by a markdown rule, when they land near each other in the diff.
    # Reading only the first is this feature's ORIGINAL BUG one level down:
    # read, then silently dropped. MEASURED on live PR #1647 comment 3925021846
    # — one comment, two distinct Major findings, of which the gate saw one.

    def test_bundled_findings_are_each_scored(self, guard_module):
        """A Major bundled AFTER a Minor must not disappear.

        This ordering is the dangerous one: the comment scores as `minor`, lands
        in the advisory list, and prints "below Major, NOT counted" — a false
        claim about a Major that was never read at all.
        """
        body = (
            "_📐 Maintainability_ | _🟡 Minor_ | _⚡ Quick win_\n\n"
            "**Prefer an explicit tie-break.**\n\n"
            "---\n\n"
            "_🗄️ Data Integrity_ | _🟠 Major_ | _🏗️ Heavy lift_\n\n"
            "**Data loss on concurrent write.**\n"
        )
        assert [guard_module._cr_severity(s)[0] for s in guard_module._cr_findings(body)] == [
            "minor",
            "major",
        ]
        with self._mock(guard_module, [self._coderabbit(1, body)]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block, "a Major bundled after a Minor was dropped"
        assert "Data loss on concurrent write" in msg

    def test_two_bundled_majors_score_twice(self, guard_module):
        """Scoring the COMMENT instead of each finding undercounts."""
        body = (
            "_🗄️ Data Integrity_ | _🟠 Major_ | _🏗️ Heavy lift_\n\n**First problem.**\n\n"
            "---\n\n"
            "_🎯 Functional Correctness_ | _🟠 Major_ | _⚡ Quick win_\n\n**Second problem.**\n"
        )
        with self._mock(guard_module, [self._coderabbit(1, body)]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block
        assert "First problem" in msg and "Second problem" in msg
        assert "2 CodeRabbit" in msg

    def test_rule_in_prose_does_not_invent_a_finding(self, guard_module):
        """A markdown rule is only a boundary when a header follows it.

        Splitting on every rule would fabricate findings out of ordinary prose,
        which is the opposite failure and just as wrong.
        """
        body = (
            "_🎯 Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n**A nit.**\n\n"
            "---\n\nJust some trailing prose, not a finding.\n"
        )
        assert len(guard_module._cr_findings(body)) == 1

    def test_oversized_category_field_keeps_its_severity(self, guard_module):
        """The field bound must not sit exactly on live data.

        MEASURED across 124 real findings, the longest category is
        `📐 Maintainability & Code Quality` at EXACTLY 32 characters. A 32-char
        bound therefore has zero margin: one vendor rename and a genuine Major
        stops parsing and is reported as "below Major".
        """
        for cat in ("📐 Maintainability & Code Quality", "📐 Maintainability & Code Quality Now"):
            body = f"_{cat}_ | _🟠 Major_ | _🏗️ Heavy lift_\n\n**Something.**"
            assert guard_module._cr_severity(body)[0] == "major", f"len {len(cat)} lost its Major"

    def test_header_shaped_but_unparseable_is_a_canary(self, guard_module, capsys):
        """"Not a header" and "a header I could not parse" are different.

        Conflating them prints an unparsed finding as "below Major" — a
        confident false statement about a level that was never read.
        """
        body = "_🔒 Security | Privacy_ | _🟠 Major_ | _🏗️ x_\n\n**Something.**"
        severity, header_seen = guard_module._cr_severity(body)
        assert (severity, header_seen) == (None, True)
        with self._mock(guard_module, [self._coderabbit(1, body)]):
            guard_module._check_inline_review_findings("100")
        assert "unknown-severity" in capsys.readouterr().err

    def test_coderabbit_unknown_severity_fails_open_with_canary(
        self, guard_module, capsys
    ):
        """A level this gate does not know must NOT silently start blocking.

        Failing closed here would wedge every merge the moment the vendor adds a
        rung to the ladder. It is surfaced instead, so an unrecognised level is
        never invisible — which is the whole point of this PR.
        """
        body = "_🔒 Security_ | _🟣 Catastrophic_ | _🏗️ Heavy lift_\n\n**Something.**"
        severity, header_seen = guard_module._cr_severity(body)
        assert (severity, header_seen) == (None, True)
        with self._mock(guard_module, [self._coderabbit(1, body)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        assert "unknown-severity" in capsys.readouterr().err

    def test_two_severity_looking_fields_are_ambiguous_not_first_wins(
        self, guard_module, capsys
    ):
        """A header field that merely ENDS in a severity word must not outrank
        the real severity field (Codex P2, PR #1677 round at d18db012).

        `_Business Critical_ | _🟡 Minor_` read as Critical because the first
        matching field won. Two severity-looking fields is a format this code
        cannot adjudicate — so it is a canary, never a guess in either
        direction: guessing high falsely blocks, guessing low hides a Major
        behind a decorative field.
        """
        body = "_Business Critical_ | _🟡 Minor_ | _⚡ Quick win_\n\n**Something.**"
        severity, header_seen = guard_module._cr_severity(body)
        assert (severity, header_seen) == (None, True)
        with self._mock(guard_module, [self._coderabbit(1, body)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        assert "unknown-severity" in capsys.readouterr().err

    def test_unanimous_duplicate_severity_words_still_resolve(self, guard_module):
        """`_Business Critical_ | _🔴 Critical_` names ONE level twice — demoting
        a real Critical to the non-blocking canary over a decorative category
        would be the worse read. Only genuine disagreement is ambiguous."""
        body = "_Business Critical_ | _🔴 Critical_ | _🏗️ Heavy lift_\n\n**X.**"
        assert guard_module._cr_severity(body)[0] == "critical"

    def test_single_severity_field_still_wins_regardless_of_position(self, guard_module):
        """CONTROL for the ambiguity rule: exactly one severity-looking field —
        in any position — must keep resolving, or the fix above is just
        blindness with better manners."""
        body = "_🎯 Functional Correctness_ | _🟠 Major_ | _🏗️ Heavy lift_\n\n**X.**"
        assert guard_module._cr_severity(body)[0] == "major"

    def test_headerless_coderabbit_original_is_a_canary_not_advisory(
        self, guard_module, capsys
    ):
        """A CodeRabbit ORIGINAL with no recognisable header is FORMAT DRIFT,
        not an advisory (Codex P2, PR #1677 round at d18db012).

        Every observed CodeRabbit finding leads with the italic pipe header; its
        absence means the bot changed its markup — exactly the drift the canary
        exists for. Classifying it "below Major" is a confident claim about a
        level that was never read, and a drifted MAJOR would ride through under
        that label.
        """
        body = "<!-- rabbit-meta -->\n\n**A finding in a format this gate has never seen.**"
        severity, header_seen = guard_module._cr_severity(body)
        assert (severity, header_seen) == (None, False)
        with self._mock(guard_module, [self._coderabbit(1, body)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        err = capsys.readouterr().err
        assert "unknown-severity" in err, (
            "a headerless CodeRabbit original was filed as an ordinary advisory"
        )

    def test_coderabbit_major_deferred_by_maintainer_still_blocks(self, guard_module):
        """#4933: a reply moving a Major to a tracker is the measured way a floor
        finding merged unfixed, so it no longer turns this BLOCK into a PASS."""
        with self._mock(
            guard_module,
            [
                self._coderabbit(1, _CR_MAJOR_BODY),
                {
                    "id": 2,
                    "reply_to": 1,
                    "login": "a-maintainer",
                    "type": "User",
                    "assoc": "OWNER",
                    "body": "Accepted — tracked separately.",
                },
            ],
        ):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block

    def test_coderabbit_major_reply_from_non_maintainer_still_blocks(self, guard_module):
        """A drive-by reply must NOT be able to silence a Major."""
        with self._mock(
            guard_module,
            [
                self._coderabbit(1, _CR_MAJOR_BODY),
                {
                    "id": 2,
                    "reply_to": 1,
                    "login": "a-passer-by",
                    "type": "User",
                    "assoc": "NONE",
                    "body": "lgtm",
                },
            ],
        ):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block

    def test_unrecognised_review_bot_is_surfaced_not_dropped(self, guard_module, capsys):
        """The silent-drop CLASS, which is not CodeRabbit-specific.

        MEASURED on live PR #1621 while building this: Codex **P3** findings hit
        the same hole — `_INLINE_P1_RE`/`_INLINE_P2_RE` match only P1 and P2, so
        every P3 ever posted fell out of the if/elif with no `else` and scored 0,
        exactly as CodeRabbit's did. `github-advanced-security[bot]` is allowlisted
        today with no matcher at all and would have been next.

        Surfaced, never scored: recognising a format is what earns a weight, and
        guessing a severity from an unknown one would be worse than the blindness.
        """
        p3 = (
            "**<sub><sub>![P3 Badge](https://img.shields.io/badge/P3-lightgrey)"
            "</sub></sub>  Keep extglob parentheses inside the pattern word**"
            "\n\nDetails."
        )
        with self._mock(guard_module, [self._codex(1, p3)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block, "an unrecognised format must not be guessed at"
        err = capsys.readouterr().err
        # A P3 is now named as an informational P3 note (#3808), still surfaced.
        assert "[P3: " in err
        assert "Keep extglob parentheses" in err

    def test_coderabbit_title_ignores_bold_inside_quoted_code(self, guard_module):
        """The title must name the FINDING, not something out of a fence.

        CodeRabbit embeds fenced blocks and collapsed `<details>` static-analysis
        output, both of which routinely carry bold text belonging to quoted code.
        Reporting that as the title misnames the finding in the very report a
        human reads to decide a merge.
        """
        body = (
            "_🔒 Security_ | _🟠 Major_ | _🏗️ Heavy lift_\n\n"
            "<details>\n<summary>x</summary>\n\n**Script executed:**\n\n</details>\n\n"
            "```shell\n**not the title**\n```\n\n"
            "**The actual finding title.**\n\nBody."
        )
        assert guard_module._coderabbit_title(body) == "The actual finding title."

    def test_coderabbit_major_combines_with_codex_score(self, guard_module):
        """One CodeRabbit Major (1.0) alone reaches the existing threshold.

        Deliberately fed through #1589's weighted machinery rather than a second
        blocking path, so there is one score and one threshold to reason about.
        """
        with self._mock(
            guard_module,
            [self._coderabbit(1, _CR_MAJOR_BODY), self._codex(2, _P2_BODY)],
        ):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block
        assert "score" in msg.lower()

    def test_inline_p1_blocks_with_title(self, guard_module):
        with self._mock(guard_module, [self._codex(1, _P1_BODY)]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block
        assert "Make queue claim atomic" in msg

    def test_inline_p2_warns_but_allows(self, guard_module, capsys):
        with self._mock(guard_module, [self._codex(1, _P2_BODY)]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert not block
        err = capsys.readouterr().err
        assert "[P2] Preserve multi-word ledger keys" in err

    # ── weighted review score: P1 = 1.0, P2 = 0.5, block at >= 1.0 ──
    def test_inline_two_p2_block(self, guard_module):
        """Two unresolved P2s score 1.0 >= threshold → BLOCK (a single P2 stays
        advisory; see test_inline_p2_warns_but_allows)."""
        with self._mock(
            guard_module, [self._codex(1, _P2_BODY), self._codex(2, _P2_BODY)]
        ):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block
        assert "score" in msg.lower()

    def test_review_override_reports_the_score_block_it_let_through(self, guard_module):
        """The merge receipt (#5027) marks inline-findings waived only when the
        sigil changed the answer: here, a score at the threshold."""
        waived: list[str] = []
        with self._mock(
            guard_module, [self._codex(1, _P2_BODY), self._codex(2, _P2_BODY)]
        ):
            block, _ = guard_module._check_inline_review_findings(
                "100", force=True, force_waived=waived
            )
        assert not block and waived == ["score"]

    def test_review_override_over_nothing_reports_nothing(self, guard_module):
        waived: list[str] = []
        with self._mock(guard_module, [self._codex(1, _P2_BODY)]):
            block, _ = guard_module._check_inline_review_findings(
                "100", force=True, force_waived=waived
            )
        assert not block and waived == []

    def test_review_override_reports_an_unread_scan(self, guard_module):
        waived: list[str] = []
        with self._mock(guard_module, [], rc=1):
            block, _ = guard_module._check_inline_review_findings(
                "100", force=True, force_waived=waived
            )
        assert not block and waived == ["unread"]

    def test_inline_p1_plus_p2_block_lists_both(self, guard_module):
        """1 P1 (1.0) + 1 P2 (0.5) = 1.5 → BLOCK; the P1 title is listed."""
        with self._mock(
            guard_module, [self._codex(1, _P1_BODY), self._codex(2, _P2_BODY)]
        ):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block
        assert "Make queue claim atomic" in msg

    def test_inline_replied_p2_excluded_from_score(self, guard_module):
        """A MAINTAINER reply acks a P2 (consciously accepted) — it drops from the
        score, so two P2s where one is replied = 0.5 < 1.0 → no block."""
        comments = [
            self._codex(1, _P2_BODY),
            self._codex(2, _P2_BODY),
            {
                "id": 3,
                "reply_to": 2,
                "login": "WingedGuardian",
                "type": "User",
                "assoc": "OWNER",
                "body": "Accepted; tracked in a follow-up.",
            },
        ]
        with self._mock(guard_module, comments):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block

    def test_inline_doc_path_p2_excluded_from_score(self, guard_module, capsys):
        """A P2 on a documentation path is not a code defect — excluded from the
        score, so two P2s where one is on CHANGELOG.md = 0.5 < 1.0 → no block. But it is
        still SURFACED as a NOTE (never silently dropped — Codex #1589 P2)."""
        comments = [
            self._codex(1, _P2_BODY, path="src/genesis/foo.py"),
            self._codex(2, _P2_BODY, path="CHANGELOG.md"),
        ]
        with self._mock(guard_module, comments):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        # The doc-path P2 must remain VISIBLE in the pre-merge report, not dropped.
        assert "[doc P2]" in capsys.readouterr().err

    # ── Documentation is prose at any depth, and the treatment is a lever ──

    @pytest.mark.parametrize(
        "path",
        [
            "AGENTS.md",
            "CLAUDE.md",
            ".claude/skills/genesis-development/SKILL.md",
            ".claude/agents/genesis-architect.md",
            "docs/architecture/CURRENT.md",
            "src/genesis/memory/NOTES.md",
            "README.rst",
            "LICENSE",
        ],
    )
    def test_documentation_is_prose_at_any_depth(self, guard_module, path):
        """Widened 2026-09-04: markdown outside `docs/` used to be treated as code.

        That meant a finding on a skill or agent prompt file could block a merge.
        The commit-time gate classifies those independently and still demands an
        adversarial review, so what this changes is only whether a REVIEWER'S
        FINDING blocks the MERGE.
        """
        assert guard_module._is_doc_path(path) is True

    @pytest.mark.parametrize(
        "path",
        [
            "docs/requirements.txt",
            "docs/conf.py",
            "docs/CMakeLists.txt",
            "src/genesis/memory/graph.py",
            "scripts/hooks/git_push_guard.py",
            "config/model_routing.yaml",
            "",
            "docs/READ\x85ME.md",
        ],
    )
    def test_non_prose_still_blocks(self, guard_module, path):
        """The allowlist stays fail-closed: only provably-prose paths are exempt.

        Includes the control-char case — `gh --jq` emits a literal NEL (0x85), and a
        path carrying one must never classify as a document.
        """
        assert guard_module._is_doc_path(path) is False

    def test_doc_findings_default_is_skip(self, guard_module, monkeypatch):
        monkeypatch.delenv("_TEST_DOC_FINDINGS_MODE", raising=False)
        monkeypatch.delenv("GENESIS_MERGE_GATE_DOC_FINDINGS", raising=False)
        monkeypatch.setattr(guard_module.os.path, "expanduser", lambda p: "/nonexistent")
        assert guard_module._doc_findings_mode() == "skip"

    @pytest.mark.parametrize("bad", ["", "  ", "yes", "SKIPP", "1", None])
    def test_unknown_mode_falls_back_to_the_documented_default(
        self, guard_module, monkeypatch, bad
    ):
        """Deliberately NOT fail-closed-to-stricter: the shipped default IS the
        permissive end by owner decision, so a malformed value must land on the
        documented default rather than silently tightening."""
        if bad is None:
            monkeypatch.delenv("_TEST_DOC_FINDINGS_MODE", raising=False)
        else:
            monkeypatch.setenv("_TEST_DOC_FINDINGS_MODE", bad)
        monkeypatch.delenv("GENESIS_MERGE_GATE_DOC_FINDINGS", raising=False)
        monkeypatch.setattr(guard_module.os.path, "expanduser", lambda p: "/nonexistent")
        assert guard_module._doc_findings_mode() == "skip"

    def test_skip_mode_a_doc_p1_does_not_block(self, guard_module, monkeypatch, capsys):
        """The whole point of the default: prose findings never block a merge."""
        monkeypatch.setenv("_TEST_DOC_FINDINGS_MODE", "skip")
        with self._mock(guard_module, [self._codex(1, _P1_BODY, path="AGENTS.md")]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        assert "[doc P1]" in capsys.readouterr().err, "surfaced, never silently dropped"

    def test_p1_only_mode_a_doc_p1_blocks_but_a_doc_p2_does_not(
        self, guard_module, monkeypatch, capsys
    ):
        """The middle setting, so it can be dialled back without another PR."""
        monkeypatch.setenv("_TEST_DOC_FINDINGS_MODE", "p1_only")
        with self._mock(guard_module, [self._codex(1, _P1_BODY, path="AGENTS.md")]):
            assert guard_module._check_inline_review_findings("100")[0] is True
        with self._mock(guard_module, [self._codex(2, _P2_BODY, path="AGENTS.md")]):
            assert guard_module._check_inline_review_findings("100")[0] is False
        assert "[doc P2]" in capsys.readouterr().err  # the doc lane, not off-diff

    def test_stricter_modes_apply_to_coderabbit_doc_findings_too(
        self, guard_module, monkeypatch, capsys
    ):
        """The mode lever must govern BOTH reviewers (Codex P2, PR #1677 round 4).

        A CodeRabbit Critical/Major carries P1-equivalent weight, so under
        `p1_only` and `score` a doc-path Major blocks exactly as a Codex doc P1
        does — otherwise the stricter setting enforced one reviewer and not the
        other. Under the default `skip` it stays non-blocking (control).
        """
        for mode in ("score", "p1_only"):
            monkeypatch.setenv("_TEST_DOC_FINDINGS_MODE", mode)
            with self._mock(guard_module, [self._coderabbit(1, _CR_MAJOR_BODY, path="AGENTS.md")]):
                block, _ = guard_module._check_inline_review_findings("100")
            assert block, f"a doc-path CodeRabbit Major did not block under {mode!r}"
        monkeypatch.setenv("_TEST_DOC_FINDINGS_MODE", "skip")
        with self._mock(guard_module, [self._coderabbit(1, _CR_MAJOR_BODY, path="AGENTS.md")]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block, "the default must keep doc findings non-blocking"
        assert "[doc CodeRabbit Critical/Major]" in capsys.readouterr().err

    def test_score_mode_restores_the_old_behaviour(self, guard_module, monkeypatch):
        """Two doc P2s = 1.0 → blocks, exactly as two code P2s would."""
        monkeypatch.setenv("_TEST_DOC_FINDINGS_MODE", "score")
        comments = [
            self._codex(1, _P2_BODY, path="AGENTS.md"),
            self._codex(2, _P2_BODY, path="docs/CURRENT.md"),
        ]
        with self._mock(guard_module, comments):
            assert guard_module._check_inline_review_findings("100")[0] is True

    def test_a_code_finding_is_unaffected_by_every_mode(self, guard_module, monkeypatch):
        """The control. Code must block in all three modes, or the lever leaks."""
        for mode in ("skip", "p1_only", "score"):
            monkeypatch.setenv("_TEST_DOC_FINDINGS_MODE", mode)
            with self._mock(guard_module, [self._codex(1, _P1_BODY, path="src/genesis/a.py")]):
                assert guard_module._check_inline_review_findings("100")[0] is True, mode

    def test_replied_p1_with_a_verified_fix_clears(self, guard_module, monkeypatch):
        """A MAINTAINER reply (author_association OWNER/MEMBER/COLLABORATOR) whose cited
        commit passes the fix test clears a P1. The test itself: test_floor_clears_on_fix."""
        monkeypatch.setattr(guard_module._FixEvidence, "verify", lambda *_a: None)
        comments = [
            self._codex(1, _P1_BODY),
            {
                "id": 2,
                "reply_to": 1,
                "login": "WingedGuardian",
                "type": "User",
                "assoc": "OWNER",
                "body": "Fixed in abc123.",
            },
        ]
        with self._mock(guard_module, comments):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block

    def test_non_maintainer_reply_does_not_acknowledge_p1(self, guard_module):
        """LOW-a: a reply from a non-authority account (NONE / throwaway / PR author
        with no push rights) must NOT silence a real P1 — it still blocks."""
        for assoc in ("NONE", "FIRST_TIME_CONTRIBUTOR", "CONTRIBUTOR", None):
            comments = [
                self._codex(1, _P1_BODY),
                {
                    "id": 2,
                    "reply_to": 1,
                    "login": "drive-by-account",
                    "type": "User",
                    "assoc": assoc,
                    "body": "lgtm",
                },
            ]
            with self._mock(guard_module, comments):
                block, msg = guard_module._check_inline_review_findings("100")
            assert block, f"assoc={assoc!r} should NOT acknowledge the P1"
            assert "Make queue claim atomic" in msg

    def test_force_override_allows(self, guard_module):
        block, _ = guard_module._check_inline_review_findings(
            "100",
            force=True,
        )
        assert not block

    def test_api_error_fails_closed(self, guard_module):
        """Unreadable inline scan → fail-CLOSED (block; PR #1434)."""
        with self._mock(guard_module, [], rc=1):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block
        assert "UNREADABLE" in msg

    def test_gh_call_paginates(self, guard_module):
        # Findings beyond REST page 1 (30 comments) must still gate —
        # the very first PR through this gate (#996) drew a P1 for it.
        # The paged fetch requests explicit per_page/page query params.
        with self._mock(guard_module, []) as run_mock:
            guard_module._check_inline_review_findings("100")
        argv = run_mock.call_args[0][0]
        assert "per_page=100" in argv
        assert "page=1" in argv

    def test_inline_fetch_uses_default_ascending_order(self, guard_module):
        # The inline scan fetches in the endpoint's DEFAULT ascending (oldest-first)
        # order — NO sort/direction params. Descending (newest-first) page-number paging
        # would never revisit page 1, so a P1 appended mid-scan on a >100-comment PR
        # could go unseen (Codex P2). Ascending puts an appended comment on the last
        # page, which sequential pagination reaches.
        with self._mock(guard_module, []) as run_mock:
            guard_module._check_inline_review_findings("100")
        # Select the COMMENTS fetch explicitly. The scan also fetches
        # pulls/N/reviews (the outside-diff channel), so `call_args` — the LAST
        # call — is no longer this one; asserting against it silently graded the
        # wrong request.
        argv = _argv_for_endpoint(run_mock, "pulls/100/comments")
        assert "sort=created" not in argv
        assert "direction=desc" not in argv
        assert any("pulls/100/comments" in tok for tok in argv)

    def test_body_fetch_uses_default_ascending_order(self, guard_module):
        with patch.object(
            guard_module.subprocess, "run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        ) as run_mock:
            guard_module._check_pr_review_findings("100")
        argv = run_mock.call_args[0][0]
        assert "sort=created" not in argv
        assert "direction=desc" not in argv
        assert any("issues/100/comments" in tok for tok in argv)

    def test_p1_beyond_first_page_blocks(self, guard_module):
        filler = [self._codex(i, "note") for i in range(1, 32)]
        with self._mock(guard_module, [*filler, self._codex(99, _P1_BODY)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block

    def test_human_inline_comments_ignored(self, guard_module):
        comments = [
            {
                "id": 1,
                "reply_to": None,
                "login": "WingedGuardian",
                "type": "User",
                "body": _P1_BODY,
            }
        ]
        with self._mock(guard_module, comments):
            block, _ = guard_module._check_inline_review_findings("100")
        # type=User AND not in the inline bot set → not an automated finding
        assert block is False

    # ── doc-path allowlist (ledger 54eb3752) ─────────────────────────────
    # A P1 whose inline finding sits on a DOCUMENTATION file does not block the
    # merge; a code file — including a code file UNDER docs/ — still blocks. Safe
    # default: any path not on the explicit allowlist blocks.
    def test_inline_p1_on_changelog_does_not_block(self, guard_module, capsys):
        with self._mock(guard_module, [self._codex(1, _P1_BODY, path="CHANGELOG.md")]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        assert "documentation" in capsys.readouterr().err.lower()

    # Every not-block doc-path test asserts its DOC-LANE marker too: the
    # off-diff lane (issue #1728) also returns not-block, so the verdict alone
    # cannot tell "exempt as documentation" from "diverted by an unlisted
    # path in _FINDING_PATHS" (architect SF, 2026-09-06).

    def test_inline_p1_on_readme_does_not_block(self, guard_module, capsys):
        with self._mock(guard_module, [self._codex(1, _P1_BODY, path="README.md")]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        assert "[doc P1]" in capsys.readouterr().err

    def test_inline_p1_under_docs_dir_does_not_block(self, guard_module, capsys):
        with self._mock(
            guard_module, [self._codex(1, _P1_BODY, path="docs/architecture/x.md")]
        ):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        assert "[doc P1]" in capsys.readouterr().err

    def test_inline_p1_on_rst_does_not_block(self, guard_module, capsys):
        with self._mock(guard_module, [self._codex(1, _P1_BODY, path="guide.rst")]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        assert "[doc P1]" in capsys.readouterr().err

    def test_inline_p1_on_a_changelog_fragment_does_not_block(self, guard_module, capsys):
        # changelog.d/ holds one changelog entry per file — the same prose that
        # would otherwise be a bullet in CHANGELOG.md. Covered by the general
        # Markdown rule rather than by a rule of its own; pinned here because a
        # PR carrying a fragment must never be blocked by a wording nit.
        #
        # THIS TEST IS WHY THE CONFTEST LOCK EXISTS. Measured on PR #1690: with
        # the fragment path absent from _FINDING_PATHS it passed through the
        # OFF-DIFF lane and proved nothing about the doc exemption it names.
        # The `[doc P1]` assertion is what distinguishes the two lanes here.
        with self._mock(
            guard_module,
            [self._codex(1, _P1_BODY, path="changelog.d/20260904210000-fixed-thing.md")],
        ):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        assert "[doc P1]" in capsys.readouterr().err

    def test_inline_p1_on_a_non_markdown_file_in_changelog_d_still_blocks(
        self, guard_module
    ):
        # The allowlist is extension-based, so a script that lands in that
        # directory is not prose and must not inherit the exemption.
        with self._mock(
            guard_module,
            [self._codex(1, _P1_BODY, path="changelog.d/generate.py")],
        ):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block

    def test_inline_p1_on_code_path_still_blocks(self, guard_module):
        with self._mock(
            guard_module, [self._codex(1, _P1_BODY, path="src/genesis/foo.py")]
        ):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block
        assert "Make queue claim atomic" in msg

    def test_inline_p1_on_a_markdown_file_no_longer_blocks(self, guard_module, capsys):
        """DELIBERATE REVERSAL (owner decision, 2026-09-04) of the old default.

        This test previously locked the opposite: a `*.md` outside `docs/` was NOT a
        doc and its findings blocked. That narrowness was itself deliberate — a `.md`
        in this repo is often an executable prompt surface — so the flip is recorded
        here rather than quietly deleted, the way the other residue-locks in this repo
        are flipped when a decision changes.

        The ground for reversing it: the COMMIT gate classifies prompt/skill surfaces
        independently (`review_enforcement_commit._is_prompt_surface`, "behavior
        surface — reviewable, never docs-skipped") and still requires an adversarial
        review to edit them. So what this changes is only whether a REVIEWER'S FINDING
        can block a MERGE on prose — not whether prose gets reviewed.

        Reversible without a code change: `merge_gate.doc_findings: score` restores
        exactly the behaviour this test used to assert (covered below).
        """
        with self._mock(guard_module, [self._codex(1, _P1_BODY, path="NOTES.md")]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        assert "[doc P1]" in capsys.readouterr().err

    def test_inline_p1_on_code_under_docs_still_blocks(self, guard_module):
        # docs/conf.py is executable Python — a finding there must still block.
        with self._mock(guard_module, [self._codex(1, _P1_BODY, path="docs/conf.py")]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block

    def test_inline_p1_missing_path_still_blocks(self, guard_module):
        # A finding with no path (malformed/absent) fails SAFE → blocks.
        with self._mock(guard_module, [self._codex(1, _P1_BODY)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block

    def test_mixed_doc_and_code_p1_blocks_naming_code(self, guard_module):
        comments = [
            self._codex(1, _P1_BODY, path="CHANGELOG.md"),
            self._codex(
                2,
                "**<sub><sub>![P1 Badge](https://img.shields.io/badge/P1-red)"
                "</sub></sub>  Real code defect in router**\n\nDetails.",
                path="src/genesis/router.py",
            ),
        ]
        with self._mock(guard_module, comments):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block
        assert "Real code defect in router" in msg
        assert "Make queue claim atomic" not in msg  # the doc P1 is not listed

    def test_jq_projects_path(self, guard_module):
        # The test seam bypasses jq, so lock the projection by asserting the argv
        # the production fetch sends includes `path: .path`.
        with self._mock(guard_module, []) as run_mock:
            guard_module._check_inline_review_findings("100")
        argv = _argv_for_endpoint(run_mock, "pulls/100/comments")
        assert any("path: .path" in tok for tok in argv)

    def test_outside_diff_channel_pins_its_endpoint_and_projection(
        self, guard_module, monkeypatch
    ):
        """The PRODUCTION fetch for the review-body channel, not the test seam.

        Without this, mutating either the endpoint path or the jq projection to
        garbage leaves the whole suite green (measured: 456 passed with both
        wrong) while the channel returns zero findings on every PR forever — a
        silent clean read on a merge gate, which is the exact vacuous-green the
        channel was built to remove. The seam that makes the other tests
        hermetic is what hides this, so it is deleted for this one case."""
        monkeypatch.delenv("_TEST_GH_PR_REVIEW_BODIES", raising=False)
        with self._mock(guard_module, []) as run_mock:
            guard_module._check_inline_review_findings("100")
        argv = _argv_for_endpoint(run_mock, "pulls/100/reviews")
        for field in ("login: .user.login", "body: .body", "state: .state"):
            assert any(field in tok for tok in argv), f"projection lost {field!r}"

    # Fail-closed allowlist (security review HIGH): a NON-prose extension under
    # docs/ must still block — the exemption is an allowlist of doc extensions,
    # NOT a denylist of a few known code extensions.
    @pytest.mark.parametrize(
        "path",
        [
            "docs/build.rs",       # Rust source
            "docs/config.yaml",    # CI/build config
            "docs/notebook.ipynb", # Jupyter (contains code)
            "docs/init.sql",       # SQL
            "docs/Script.java",    # Java
            "docs/deploy.ps1",     # PowerShell
            "docs/Makefile",       # extensionless build file (now fail-closed)
        ],
    )
    def test_inline_p1_non_prose_under_docs_still_blocks(self, guard_module, path):
        with self._mock(guard_module, [self._codex(1, _P1_BODY, path=path)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block, f"{path!r} under docs/ is not prose — must block"

    def test_inline_p1_trailing_newline_path_blocks(self, guard_module):
        # Security review LOW: a trailing newline must not defeat the exemption.
        with self._mock(guard_module, [self._codex(1, _P1_BODY, path="docs/conf.py\n")]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block

    def test_inline_p1_on_license_no_ext_does_not_block(self, guard_module, capsys):
        with self._mock(guard_module, [self._codex(1, _P1_BODY, path="LICENSE")]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        assert "[doc P1]" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "path",
        [
            "docs/requirements.txt",   # pip deps (repo classifies as config)
            "docs/constraints.txt",    # pip constraints
            "docs/CMakeLists.txt",     # CMake build
            "docs/meson_options.txt",  # Meson build
            "docs/guide.txt",          # plain .txt is ambiguous → fail-closed
        ],
    )
    def test_inline_p1_txt_manifest_or_ambiguous_under_docs_blocks(
        self, guard_module, path
    ):
        # Codex P1: `.txt` is NOT an unambiguous doc extension — a build/dep
        # manifest carries it too. Only a known doc STEM (LICENSE.txt) is prose.
        with self._mock(guard_module, [self._codex(1, _P1_BODY, path=path)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block, f"{path!r} is an ambiguous .txt — must block"

    @pytest.mark.parametrize("path", ["LICENSE.txt", "README.txt", "docs/README.txt"])
    def test_inline_p1_known_stem_txt_does_not_block(self, guard_module, path, capsys):
        # A doc-named STEM pins the file as prose, so .txt is safe there.
        with self._mock(guard_module, [self._codex(1, _P1_BODY, path=path)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        assert "[doc P1]" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "path",
        [
            "docs/guide\x7f.md",  # DEL
            "docs/guide\x85.md",  # NEL (C1) — gh --jq emits literally
            "docs/guide\x9f.md",  # C1 upper bound
        ],
    )
    def test_inline_p1_c1_del_control_char_path_blocks(self, guard_module, path):
        # Codex P2: reject the COMPLETE control range (DEL + C1), not just C0.
        with self._mock(guard_module, [self._codex(1, _P1_BODY, path=path)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block


# ── Diff-scoped inline findings (issue #1728) ─────────────────────────────
#
# Module-level comment factories for the class below. Same shapes as
# TestCheckInlineReviewFindings' bound helpers (which carry no state);
# duplicated as module functions rather than inherited, because subclassing
# that class would re-run its entire suite under a second name.


def _cr_c(cid, body, reply_to=None, path=None):
    d = {
        "id": cid,
        "reply_to": reply_to,
        "login": "coderabbitai[bot]",
        "type": "Bot",
        "body": body,
    }
    if path is not None:
        d["path"] = path
    return d


def _codex_c(cid, body, reply_to=None, path=None):
    d = {
        "id": cid,
        "reply_to": reply_to,
        "login": "chatgpt-codex-connector[bot]",
        "type": "Bot",
        "body": body,
    }
    if path is not None:
        d["path"] = path
    return d


def _mock_inline(guard_module, comments, rc=0):
    return patch.object(
        guard_module.subprocess,
        "run",
        return_value=subprocess.CompletedProcess(
            args=[],
            returncode=rc,
            stdout="\n".join(json.dumps(c) for c in comments),
            stderr="",
        ),
    )


def _cr_major(title: str) -> str:
    """A CodeRabbit Major body in the verbatim live header format, custom title."""
    return f"_🔒 Security & Privacy_ | _🟠 Major_ | _⚡ Quick win_\n\n**{title}**\n\nDetails."


class TestDiffScopedInlineFindings:
    """A finding is SCORED only when its path is inside the PR's diff (issue #1728).

    MEASURED on live PR #1541 (gate run 2026-09-05): the inline score reached 7.0
    with 4 of 7 CodeRabbit Critical/Major findings anchored on files ABSENT from
    the PR's diff — base-branch content stamped onto the PR by a merge of main.
    The gate scored them at full weight because nothing compared a finding's
    ``path`` to the PR's changed-file set.

    The contract under test: off-diff findings are surfaced (labeled base-branch)
    and excluded from the score; a missing/null path is always scored (a pathless
    finding must never be silently discounted); an unreadable changed-file set
    scores everything (status quo) and says so. The autouse ``_hermetic_pr_files``
    fixture pins the changed-file set to ``src/benign.py``, the in-diff control.
    """

    # The off-diff vacuity lock (tests/test_hooks/conftest.py) is declared PER
    # TEST below, never once for the class. A class-level blanket was written
    # first and rejected in review: it exempted all 11 tests including future
    # ones, and it was already covering a real instance of the very defect the
    # lock exists for — `test_off_diff_codex_p2_pair_not_scored` asserted only
    # `not block`, with nothing to distinguish "the P2s were correctly
    # unscored" from "the P2 pattern stopped matching and there were no
    # findings at all". Declaring per test keeps each exemption attached to the
    # test that earned it.

    def test_off_diff_coderabbit_major_not_scored(self, guard_module, capsys, offdiff_lock):
        """RED before the fix: an off-diff Major blocked at full weight."""
        offdiff_lock.expected()
        with _mock_inline(guard_module, [_cr_c(1, _CR_MAJOR_BODY, path="src/other.py")]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert not block, f"off-diff CodeRabbit Major was scored: {msg}"
        err = capsys.readouterr().err
        assert "outside this PR's diff" in err
        assert "src/other.py" in err

    def test_in_diff_coderabbit_major_still_blocks(self, guard_module):
        """The control: scoping must not blind the gate to in-diff findings."""
        with _mock_inline(guard_module, [_cr_c(1, _CR_MAJOR_BODY, path="src/benign.py")]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block
        assert "Track unresolved reparsing prefixes" in msg

    def test_pathless_coderabbit_major_still_blocks(self, guard_module):
        """No ``path`` key at all (file-level/outdated comment) → scored.

        A pathless finding must never be silently discounted by a check that
        needs a path to run.
        """
        with _mock_inline(guard_module, [_cr_c(1, _CR_MAJOR_BODY)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block

    def test_null_path_coderabbit_major_still_blocks(self, guard_module):
        """Explicit ``path: null`` (GitHub emits it on outdated comments) → scored."""
        c = _cr_c(1, _CR_MAJOR_BODY)
        c["path"] = None
        with _mock_inline(guard_module, [c]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block

    def test_unreadable_file_set_scores_everything_with_note(
        self, guard_module, capsys, monkeypatch
    ):
        """Changed-file set unreadable → status quo (score all) + a loud NOTE.

        Fail direction chosen deliberately: scoring everything is the STRICTER
        direction, so an API failure can never let a real finding through —
        it can only re-create the pre-fix behavior, announced.
        """
        monkeypatch.setenv("_TEST_GH_PR_FILES", "__error__")
        with _mock_inline(guard_module, [_cr_c(1, _CR_MAJOR_BODY, path="src/other.py")]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block, "unreadable file set must keep the old scoring, not skip it"
        assert "diff scoping unavailable" in capsys.readouterr().err

    def test_off_diff_codex_p1_not_scored(self, guard_module, capsys, offdiff_lock):
        """Codex findings get the same scoping — the mechanism is reviewer-agnostic."""
        offdiff_lock.expected()
        with _mock_inline(guard_module, [_codex_c(1, _P1_BODY, path="src/other.py")]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert not block, f"off-diff Codex P1 was scored: {msg}"
        assert "outside this PR's diff" in capsys.readouterr().err

    def test_off_diff_codex_p2_pair_not_scored(self, guard_module, capsys, offdiff_lock):
        """Two off-diff P2s would sum to the 1.0 threshold — neither may score.

        The `[off-diff P2]` assertion is load-bearing, not decoration: without
        it, `not block` holds just as well when `_INLINE_P2_RE` stops matching
        `_P2_BODY` and there are no findings at all. That is the vacuity this
        file's lock exists to catch, and this test was a live instance of it
        until a review round 2026-09-08 found it hiding under a class-wide
        exemption.
        """
        offdiff_lock.expected()
        comments = [
            _codex_c(1, _P2_BODY, path="src/other.py"),
            _codex_c(2, _P2_BODY, path="src/third.py"),
        ]
        with _mock_inline(guard_module, comments):
            block, msg = guard_module._check_inline_review_findings("100")
        assert not block, f"off-diff P2 pair reached the threshold: {msg}"
        assert "[off-diff P2]" in capsys.readouterr().err

    def test_maintainer_replied_off_diff_excluded_silently(self, guard_module, capsys):
        """Engagement is checked FIRST: a replied off-diff finding is already
        handled, so it must not be re-listed in the off-diff NOTE either."""
        comments = [
            _cr_c(1, _CR_MAJOR_BODY, path="src/other.py"),
            {
                "id": 2,
                "reply_to": 1,
                "login": "owner",
                "type": "User",
                "assoc": "OWNER",
                "body": "acknowledged — tracked in the base-branch issue",
            },
        ]
        with _mock_inline(guard_module, comments):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        assert "outside this PR's diff" not in capsys.readouterr().err

    def test_empty_changed_file_set_scores_everything_with_note(
        self, guard_module, monkeypatch, capsys
    ):
        """An EMPTY file set is treated as UNRESOLVABLE, not as an answer
        (security review HIGH, 2026-09-06): a 200-with-zero-rows response is
        indistinguishable from a transiently-degraded one, and the ambiguous
        reading must never discount every finding on the PR. Scoped to this
        check only — the hook-surface consumer keeps ``[]`` = "no hook files"
        (an empty PR truly has none, and it fails closed on ``None``)."""
        monkeypatch.setenv("_TEST_GH_PR_FILES", "")
        with _mock_inline(guard_module, [_cr_c(1, _CR_MAJOR_BODY, path="src/other.py")]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block, "empty file set must fail toward scoring, never discounting"
        assert "diff scoping unavailable" in capsys.readouterr().err

    def test_rename_source_counts_as_in_diff(self, guard_module, monkeypatch):
        """A comment left on the pre-rename path still scores — the changed-file
        set includes rename SOURCES via ``previous_filename``."""
        monkeypatch.setenv(
            "_TEST_GH_PR_FILES",
            '{"filename": "src/new_name.py", "previous_filename": "src/old_name.py"}',
        )
        with _mock_inline(guard_module, [_cr_c(1, _CR_MAJOR_BODY, path="src/old_name.py")]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block

    # ── Acceptance replay: PR #1541, the measured motivating case ──────────

    # The PR's REAL changed-file list (gh api pulls/1541/files, 2026-09-06;
    # 24 files, no renames) and the REAL paths of its 8 top-level CodeRabbit
    # Major findings: 3 on files in the diff, 5 on base-branch files stamped
    # by merges of main. Bodies use the verbatim live header format with
    # synthetic titles — the load-bearing data here is the path set.
    _PR1541_FILES = [
        "CHANGELOG.md",
        "config/model_routing.yaml",
        "config/session_ledger_shadow.yaml",
        "docs/architecture/CURRENT.md",
        "scripts/genesis_precompact.py",
        "scripts/ledger_shadow_report.py",
        "src/genesis/db/crud/session_charters.py",
        "src/genesis/db/crud/session_ledger_shadow.py",
        "src/genesis/db/migrations/20260904231054_session_ledger_ambient_extractor.py",
        "src/genesis/db/schema/_tables.py",
        "src/genesis/mcp/health/session_charter_tools.py",
        "src/genesis/mcp/health/settings.py",
        "src/genesis/session_awareness/ledger_extractor.py",
        "src/genesis/session_awareness/ledger_shadow_config.py",
        "src/genesis/session_awareness/ledger_worker.py",
        "src/genesis/session_awareness/repo_pulse_worker.py",
        "src/genesis/session_charter.py",
        "tests/test_db/test_migration_0059_session_ledger_shadow.py",
        "tests/test_db/test_migration_ambient_extractor.py",
        "tests/test_db/test_session_charters_crud.py",
        "tests/test_scripts/test_ledger_shadow_report.py",
        "tests/test_session_awareness/test_ledger_extractor.py",
        "tests/test_session_awareness/test_ledger_shadow_config.py",
        "tests/test_session_awareness/test_ledger_worker.py",
    ]
    _PR1541_IN_DIFF_MAJORS = [
        "src/genesis/session_awareness/ledger_shadow_config.py",
        "src/genesis/session_awareness/ledger_worker.py",
        "src/genesis/session_awareness/ledger_worker.py",
    ]
    _PR1541_OFF_DIFF_MAJORS = [
        ".github/workflows/ci.yml",
        "scripts/genesis_session_context.py",
        "src/genesis/db/crud/ego_intentions.py",
        "src/genesis/db/migrations/0088_ego_intentions_origin.py",
        "src/genesis/session_awareness/repo_pulse_gh.py",
    ]

    def test_acceptance_replay_pr1541(self, guard_module, capsys, monkeypatch, offdiff_lock):
        """Replay #1728's measured defect: base-branch Majors drop from the
        score, in-diff Majors still block.

        With the full current comment set (8 Majors: 3 in-diff, 5 off-diff,
        none replied) the pre-fix score is 8.0; scoped, it is 3.0 — still a
        block, on exactly the findings that are this PR's to answer.
        """
        offdiff_lock.expected()  # 5 of the 8 Majors route off-diff by design
        monkeypatch.setenv(
            "_TEST_GH_PR_FILES",
            "\n".join(
                json.dumps({"filename": f, "previous_filename": None})
                for f in self._PR1541_FILES
            ),
        )
        comments = []
        for i, path in enumerate(self._PR1541_IN_DIFF_MAJORS):
            comments.append(_cr_c(100 + i, _cr_major(f"in-diff finding {i}"), path=path))
        for i, path in enumerate(self._PR1541_OFF_DIFF_MAJORS):
            comments.append(_cr_c(200 + i, _cr_major(f"base-branch finding {i}"), path=path))
        with _mock_inline(guard_module, comments):
            block, msg = guard_module._check_inline_review_findings("1541")
        assert block, "the 3 in-diff Majors must still block"
        assert "review score 3.0" in msg
        assert "3 CodeRabbit" in msg
        err = capsys.readouterr().err
        assert "5 CodeRabbit" in err and "outside this PR's diff" in err
        assert "0088_ego_intentions_origin" in err


class TestOffDiffLockItself:
    """The lock is test infrastructure, so it needs its own lock.

    ``OffDiffLock.MARKER`` is a string copied out of the guard's stderr format.
    If that label is ever reworded, the lock stops matching and goes SILENTLY
    blind — every vacuous test it exists to catch starts passing again, with no
    failure anywhere to say so. That is the same class of silent-blindness the
    lock was built to close, one layer up, so it is pinned against the guard's
    REAL output rather than against a hand-copied literal.
    """

    @pytest.fixture(autouse=True)
    def _this_class_drives_the_off_diff_lane_on_purpose(self, offdiff_lock):
        offdiff_lock.expected()

    # EVERY discount lane, not just one. `_check_inline_review_findings` has
    # three `_off_diff(...) -> continue` sites feeding three lists, each with
    # its own printed label. A drift test that exercises only one proves
    # `MARKER` matches THAT lane and says nothing about the others — so
    # rewording the CodeRabbit label alone (the HIGHEST-weight lane, 1.0 each
    # against a 1.0 block threshold) would leave the test green while the lock
    # went blind exactly where it matters most. Found in review 2026-09-08.
    @pytest.mark.parametrize(
        ("comment_factory", "label"),
        [
            (lambda: _cr_c(1, _CR_MAJOR_BODY, path="src/not_in_the_diff.py"),
             "[off-diff CodeRabbit Critical/Major]"),
            (lambda: _codex_c(1, _P1_BODY, path="src/not_in_the_diff.py"), "[off-diff P1]"),
            (lambda: _codex_c(1, _P2_BODY, path="src/not_in_the_diff.py"), "[off-diff P2]"),
        ],
        ids=["coderabbit_major", "codex_p1", "codex_p2"],
    )
    def test_marker_matches_the_guard_s_real_off_diff_output(
        self, guard_module, capsys, comment_factory, label
    ):
        """Drift guard: run each real lane, match the real bytes.

        RED if anyone rewords an `[off-diff …]` label without updating MARKER.
        """
        with _mock_inline(guard_module, [comment_factory()]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block, "precondition: an off-diff finding is not scored"

        err = capsys.readouterr().err
        assert label in err, f"lane label drifted: {label!r} is no longer printed"
        probe = OffDiffLock()
        probe.record(err)
        assert probe.routed_off_diff, (
            f"OffDiffLock.MARKER no longer covers the {label} lane — "
            "the lock is blind there and every vacuous test now passes silently"
        )

    @pytest.mark.parametrize(
        ("comment_factory", "label"),
        [
            (lambda p: _cr_c(1, _CR_MAJOR_BODY, path=p),
             "[off-diff CodeRabbit Critical/Major]"),
            (lambda p: _codex_c(1, _P1_BODY, path=p), "[off-diff P1]"),
            (lambda p: _codex_c(1, _P2_BODY, path=p), "[off-diff P2]"),
        ],
        ids=["coderabbit_major", "codex_p1", "codex_p2"],
    )
    def test_an_off_diff_path_cannot_write_to_the_terminal(
        self, guard_module, capsys, comment_factory, label
    ):
        """The REST of the population, found while fixing one member of it.

        Codex's round-1 finding on PR #2005 was that a contributor-controlled
        path interpolated into gate output can forge or conceal the surrounding
        verdict. It was fixed in the findings distribution — and in NO other
        site, though four more printed a path raw and predate that PR. Fixing a
        class in one place is not fixing the population.

        The exposure is the one this file's own `_safe_title` docstring records
        as MEASURED: CR + `ESC[2K` redraws the line as a counterfeit
        `merge-with :` command with `--match-head-commit` absent, stripping the
        TOCTOU binding from a command the operator is told to copy verbatim.
        These lanes are the NON-blocking ones, which the same docstring notes is
        the dangerous half — the operator reads the verdict as passing.

        Note the path must still be RECOGNISABLE afterwards: a renderer that
        neutralised by deleting everything would pass a residue check while
        making the note useless.
        """
        hostile = "src/\x1b[2K\rnot_in_the_diff.py"
        with _mock_inline(guard_module, [comment_factory(hostile)]):
            guard_module._check_inline_review_findings("100")
        err = capsys.readouterr().err
        assert label in err, "precondition: this lane still prints"
        residue = [
            c for c in err if guard_module._gate_text_unsafe(c) and c != "\n"
        ]
        assert not residue, f"terminal-acting characters reached the report: {residue!r}"
        assert "not_in_the_diff.py" in err, "the path must still name its file"

    def test_an_in_diff_finding_trips_nothing(self, guard_module, capsys):
        """Negative control: without it, a MARKER of '' would pass the test above."""
        with _mock_inline(guard_module, [_codex_c(1, _P1_BODY, path="src/benign.py")]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block, "precondition: an in-diff P1 blocks"

        probe = OffDiffLock()
        probe.record(capsys.readouterr().err)
        assert not probe.routed_off_diff

    def test_declaring_is_what_separates_intent_from_accident(self):
        """The opt-in is a declaration, and nothing else sets it."""
        probe = OffDiffLock()
        probe.record("  [off-diff P1] something (src/x.py)")
        assert probe.routed_off_diff
        assert not probe.declared, "a lock must not declare itself"
        probe.expected()
        assert probe.declared

    # ── Does the lock actually FAIL a run? Only an exit code proves that. ──
    #
    # Every assertion above grades the lock's BOOKKEEPING. None of them would
    # notice if the `pytest.fail` were deleted, because a disarmed lock leaves
    # this whole suite green — which is the exact shape ("green while the thing
    # it claims is false") the lock exists to stop. So the enforcement is proved
    # the only way it can be: run pytest as a child process over a throwaway
    # test and read the exit code.

    @staticmethod
    def _run_child_pytest(tmp_path, body: str) -> subprocess.CompletedProcess:
        """Run one generated test under a COPY of the real conftest.

        The env is SCRUBBED of this suite's own seams: the conftest fixtures set
        ``_TEST_*`` via ``monkeypatch.setenv``, which mutates ``os.environ`` in
        this process, and a plain ``subprocess.run`` would hand the child a
        parent-state inheritance nobody chose. ``PYTEST_ADDOPTS`` goes too — CI
        sets it, and a child that silently picks up extra options is a child
        that can pass or fail for a reason the test never states.
        """
        conftest_src = Path(__file__).resolve().parent / "conftest.py"
        (tmp_path / "conftest.py").write_text(conftest_src.read_text())
        (tmp_path / "test_generated.py").write_text(body)
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("_TEST_") and k != "PYTEST_ADDOPTS"
        }
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
            capture_output=True,
            text=True,
            # MEASURED 0.63-0.77s per child. 120s is ~160x that: headroom for a
            # loaded shared box, not a guess about how long pytest takes.
            timeout=120,
            cwd=str(tmp_path),
            env=env,
        )

    def test_an_undeclared_off_diff_test_actually_fails(self, tmp_path):
        """The load-bearing one: a vacuous test must NOT come out green."""
        result = self._run_child_pytest(
            tmp_path,
            "import sys\n"
            "def test_looks_fine():\n"
            "    print('  [off-diff P1] x (src/a.py)', file=sys.stderr)\n"
            "    assert True  # the bare not-block assertion, in miniature\n",
        )
        assert result.returncode != 0, (
            "the lock did not fail an undeclared off-diff test — it is DISARMED\n"
            f"stdout:\n{result.stdout}"
        )
        assert "OFF-DIFF lane" in result.stdout

    def test_it_fails_even_when_the_test_drains_its_own_stderr(self, tmp_path):
        """The drain case — this is why the mechanism is what it is.

        ~20 of the exposed tests call ``capsys.readouterr()`` in the body, which
        EMPTIES the buffer. A teardown-only read sees nothing in exactly those
        tests, and a ``sys.stderr`` wrapper installed at fixture-setup time is
        discarded when pytest reinstalls capture for the call phase (MEASURED: 0
        chunks recorded). Wrapping ``readouterr`` is what survives a drain, and
        this test is what would go RED if someone "simplified" it back.
        """
        result = self._run_child_pytest(
            tmp_path,
            "import sys\n"
            "def test_drains_its_own_stderr(capsys):\n"
            "    print('  [off-diff P1] x (src/a.py)', file=sys.stderr)\n"
            "    assert '[off-diff' in capsys.readouterr().err\n",
        )
        assert result.returncode != 0, (
            "a test that drained its own stderr slipped the lock — the recording "
            f"mechanism no longer survives readouterr()\nstdout:\n{result.stdout}"
        )
        # A nonzero exit alone is NOT enough: a conftest that stops importing in
        # the copied tmp_path exits 4, which satisfies `!= 0` while this test
        # silently stops discriminating the readouterr wrap from a sys.stderr
        # wrap — the single thing it exists to pin.
        assert "OFF-DIFF lane" in result.stdout, (
            f"the child failed for some reason other than the lock firing:\n{result.stdout}"
        )

    def test_a_declared_off_diff_test_passes(self, tmp_path):
        """Control: the opt-in must actually let a legitimate test through.

        Without this, a lock that failed EVERY test would satisfy the case above.
        """
        result = self._run_child_pytest(
            tmp_path,
            "import sys\n"
            "def test_off_diff_is_my_subject(offdiff_lock):\n"
            "    offdiff_lock.expected()\n"
            "    print('  [off-diff P1] x (src/a.py)', file=sys.stderr)\n",
        )
        assert result.returncode == 0, f"the opt-in did not clear the lock\n{result.stdout}"

    def test_a_clean_test_passes(self, tmp_path):
        """Second control: the lock must be inert on ordinary tests."""
        result = self._run_child_pytest(
            tmp_path,
            "import sys\n"
            "def test_ordinary():\n"
            "    print('nothing off-diff here', file=sys.stderr)\n",
        )
        assert result.returncode == 0, f"the lock fired on a clean test\n{result.stdout}"


class TestResolvePrNumber:
    """Fail-closed PR resolution: no-arg `gh pr merge` used to skip
    every merge gate (the gates only ran under `if pr_num:`)."""

    @pytest.mark.parametrize(
        ("cmd", "expected"),
        [
            ("gh pr merge 123 --squash", "123"),
            ("gh pr merge #77 --admin", "77"),
            ("gh pr merge https://github.com/o/r/pull/456 --squash", "456"),
            ('gh pr merge --subject "fix 123 things" 55', "55"),
        ],
    )
    def test_extract_variants(self, guard_module, cmd, expected):
        assert guard_module._extract_pr_number(cmd) == expected

    @pytest.mark.parametrize(
        ("cmd", "expected"),
        [
            # Digits in a CHAINED command must not stand in for the target
            # (`; echo 456` merges 123, not 456). 2026-07-10 review P1.
            ("gh pr merge --admin 123; echo 456", "123"),
            ("gh pr merge 123 && echo 999", "123"),
            ("gh pr merge --admin xyz; echo 456", None),  # no number → fall back
            ("gh pr merge 5 | tee 777", "5"),
            ("gh pr merge --admin xyz\necho 456", None),  # newline chain
            ("gh pr merge 123\necho 456", "123"),
            # A dangling value flag must NOT swallow the separator as its value
            # and then read a CHAINED command's digits (E3 guard: naive value-
            # skipping would return 999 here). 2026-08-19.
            ("gh pr merge --subject ; gh pr merge 999", None),
            ("gh pr merge -db ; gh pr merge 999", None),
        ],
    )
    def test_stops_at_shell_separator(self, guard_module, cmd, expected):
        assert guard_module._extract_pr_number(cmd) == expected

    def test_quoted_digits_not_a_pr_number(self, guard_module):
        # shlex keeps the quoted arg whole — '123' inside --subject must
        # not resolve as the PR number.
        cmd = 'gh pr merge --subject "fix 123"'
        assert guard_module._extract_pr_number(cmd) is None

    @pytest.mark.parametrize(
        ("cmd", "expected"),
        [
            # E3 (2026-08-19): an UNQUOTED numeric value that gh consumes as a
            # value-flag's argument must NOT be read as the PR number — gh takes
            # the trailing bare positional as the PR. `gh pr merge --subject 123 5`
            # merges PR 5 (subject "123"); the old loop returned 123 (the flag
            # value) → the gates checked the WRONG PR. Long, short, cluster,
            # and non-shadow (--match-head-commit / --repo) value flags all apply.
            ("gh pr merge --subject 123 5", "5"),
            ("gh pr merge -t 123 5", "5"),
            ("gh pr merge --body 123 5", "5"),
            ("gh pr merge --match-head-commit 123 5 --admin", "5"),
            ("gh pr merge --repo 123 5", "5"),
            ("gh pr merge -db 123 5", "5"),  # -d(bool)+-b(value): -b eats 123
        ],
    )
    def test_unquoted_flag_value_not_pr_number(self, guard_module, cmd, expected):
        assert guard_module._extract_pr_number(cmd) == expected

    @pytest.mark.parametrize(
        ("cmd", "expected"),
        [
            # GLUED value flags (sibling of E3, found in adversarial review): a
            # `--flag=value` long or a `-fvalue` short does NOT consume a next
            # token, so it falls through to the positional matchers — and the URL
            # matcher's `\S*` prefix would read a `/pull/N` smuggled INSIDE the
            # value as the PR while gh merges the trailing positional. A positional
            # PR ref never starts with '-'; the matchers must skip '-'-prefixed
            # tokens. gh merges 5 in every case here.
            ("gh pr merge --body=https://github.com/o/r/pull/999 5", "5"),
            ("gh pr merge -bhttps://github.com/o/r/pull/999 5", "5"),
            ("gh pr merge --body-file=/tmp/x/pull/42 5", "5"),
        ],
    )
    def test_glued_flag_value_url_not_pr_number(self, guard_module, cmd, expected):
        assert guard_module._extract_pr_number(cmd) == expected

    @pytest.mark.parametrize(
        ("cmd", "expected"),
        [
            # Regression LOCKS (must stay green): a positional BEFORE any flag is
            # still the PR; a GLUED long value flag never leaks its digits.
            ("gh pr merge 123 --subject 456", "123"),
            ("gh pr merge --subject=99 5", "5"),
            ("gh pr merge -db123 5", "5"),  # glued short value: -b's value is 123
            ("gh pr merge -- 5", "5"),  # -- end-of-options: the positional still resolves
        ],
    )
    def test_positional_pr_still_resolved(self, guard_module, cmd, expected):
        assert guard_module._extract_pr_number(cmd) == expected

    def test_resolves_current_branch_pr(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout="88\n",
                stderr="",
            ),
        ):
            assert guard_module._resolve_pr_number("gh pr merge --squash") == "88"

    def test_unresolvable_returns_none(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr="no pr",
            ),
        ):
            assert guard_module._resolve_pr_number("gh pr merge --squash") is None

    def test_explicit_repo_numberless_fails_closed_without_gh(self, guard_module):
        # explicit user --repo + no number + no cwd → None WITHOUT touching gh
        # (gh pr view --repo errors without a selector; resolving a cwd-branch PR
        # and gating it against a DIFFERENT repo is the wrong-PR bug).
        with patch.object(guard_module.subprocess, "run", side_effect=AssertionError):
            assert guard_module._resolve_pr_number("gh pr merge --squash", repo="o/r") is None

    def test_derived_cwd_numberless_resolves_without_repo_flag(self, guard_module):
        # A merge whose repo was DERIVED from cwd (F3): the numberless branch PR
        # resolves by running gh IN that cwd with NO --repo — so it doesn't hit
        # the `--repo needs a selector` error the previous line guards against.
        with patch.object(
            guard_module.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="88\n"),
        ) as run:
            got = guard_module._resolve_pr_number("gh pr merge --squash", repo="o/r", cwd="/wt")
        assert got == "88"
        argv = run.call_args_list[0].args[0]
        assert "--repo" not in argv
        assert run.call_args_list[0].kwargs.get("cwd") == "/wt"


# ── CI-status merge gate (_pr_ci_status / _has_ci_override) ───────────────


class TestPrCiStatus:
    """The CI classifier that blocks red/pending merges (env-injected, no net)."""

    @staticmethod
    def _set(monkeypatch, checks):
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps(checks))

    def test_all_success_is_green(self, guard_module, monkeypatch):
        self._set(
            monkeypatch,
            [
                {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"name": "lint", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        )
        assert guard_module._pr_ci_status("1") == ("green", [])

    def test_failure_is_red(self, guard_module, monkeypatch):
        self._set(
            monkeypatch,
            [
                {"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"},
                {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        )
        assert guard_module._pr_ci_status("1") == ("red", ["test"])

    def test_in_progress_is_pending(self, guard_module, monkeypatch):
        self._set(
            monkeypatch,
            [
                {"name": "test", "status": "IN_PROGRESS", "conclusion": None},
                {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        )
        assert guard_module._pr_ci_status("1") == ("pending", ["test"])

    def test_red_beats_pending(self, guard_module, monkeypatch):
        self._set(
            monkeypatch,
            [
                {"name": "test", "conclusion": "FAILURE"},
                {"name": "build", "status": "IN_PROGRESS"},
            ],
        )
        assert guard_module._pr_ci_status("1")[0] == "red"

    def test_skipped_and_neutral_ignored(self, guard_module, monkeypatch):
        self._set(
            monkeypatch,
            [
                {"name": "test", "workflowName": "CI", "conclusion": "SUCCESS"},
                {"name": "opt", "conclusion": "SKIPPED"},
                {"name": "info", "conclusion": "NEUTRAL"},
            ],
        )
        assert guard_module._pr_ci_status("1") == ("green", [])

    def test_legacy_statuscontext_failure_is_red(self, guard_module, monkeypatch):
        self._set(monkeypatch, [{"context": "legacy-ci", "state": "FAILURE"}])
        assert guard_module._pr_ci_status("1") == ("red", ["legacy-ci"])

    def test_empty_rollup_is_absent(self, guard_module, monkeypatch):
        # A READABLE, genuinely-empty rollup ("[]") = zero checks = CI has not run.
        # This is DISTINCT from "unknown" (could not read): it is a definite fact,
        # so it is "absent" — the canonical-repo merge arm fail-CLOSES on it.
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", "[]")
        assert guard_module._pr_ci_status("1") == ("absent", [])

    def test_no_output_is_unknown(self, guard_module, monkeypatch):
        # An EMPTY string (gh produced no output) is NOT a readable empty list — we
        # cannot tell zero-checks from a silent read failure, so it stays fail-open
        # "unknown", never "absent".
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", "")
        assert guard_module._pr_ci_status("1") == ("unknown", [])

    def test_garbage_is_unknown(self, guard_module, monkeypatch):
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", "not-json")
        assert guard_module._pr_ci_status("1") == ("unknown", [])

    def test_non_ci_payload_is_unknown_fail_open(self, guard_module, monkeypatch):
        # e.g. a review-comment mock other tests inject — must not be read as red.
        # A NON-empty payload with no CI-shaped entries stays "unknown" (we saw
        # something but recognized no CI verdict) — NOT "absent" (which is zero checks).
        self._set(monkeypatch, [{"login": "codex", "body": "FAILURE somewhere"}])
        assert guard_module._pr_ci_status("1") == ("unknown", [])


class TestPrCiStatusSelfWorkflow:
    """Actions self-exclusion (issue #1670): when the gate runs as a check run,
    its own rollup entries are dropped — the check may never vouch for or block
    on itself. Without it every run sees its own IN_PROGRESS and deadlocks, and
    a same-head re-run inherits its predecessor's FAILURE. Conftest scrubs the
    pair for all other tests; here we setenv per case."""

    @staticmethod
    def _actions(monkeypatch, workflow="merge-gate", job="genesis-merge-gate"):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_WORKFLOW", workflow)
        monkeypatch.setenv("GITHUB_JOB", job)

    def test_own_in_progress_run_does_not_pending(self, guard_module, monkeypatch):
        # THE self-deadlock case: our own check is IN_PROGRESS while we classify.
        self._actions(monkeypatch)
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps([
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "genesis-merge-gate", "workflowName": "merge-gate",
             "status": "IN_PROGRESS", "conclusion": None},
        ]))
        assert guard_module._pr_ci_status("1") == ("green", [])

    def test_own_prior_failure_does_not_red(self, guard_module, monkeypatch):
        # Same-head re-run (a review/comment trigger): the predecessor run's
        # FAILURE must not be inherited as our own verdict.
        self._actions(monkeypatch)
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps([
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "genesis-merge-gate", "workflowName": "merge-gate",
             "status": "COMPLETED", "conclusion": "FAILURE"},
        ]))
        assert guard_module._pr_ci_status("1") == ("green", [])

    def test_other_workflow_still_classified(self, guard_module, monkeypatch):
        # Only OUR workflow is excluded — a red "CI" check still blocks.
        self._actions(monkeypatch)
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps([
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "genesis-merge-gate", "workflowName": "merge-gate",
             "status": "IN_PROGRESS", "conclusion": None},
        ]))
        assert guard_module._pr_ci_status("1") == ("red", ["test"])

    def test_only_own_run_is_absent(self, guard_module, monkeypatch):
        # Rollup containing ONLY our own run = zero other checks ran — the same
        # definite "CI has not run" fact as a literally-empty rollup.
        self._actions(monkeypatch)
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps([
            {"name": "genesis-merge-gate", "workflowName": "merge-gate",
             "status": "IN_PROGRESS", "conclusion": None},
        ]))
        assert guard_module._pr_ci_status("1") == ("absent", [])

    def test_local_path_excludes_the_mirror_check(self, guard_module, monkeypatch):
        # GITHUB_ACTIONS absent (interactive merge path): the advisory check is
        # only a MIRROR of this gate's verdict, so it must never classify — a
        # red mirror would double-count real blocks as `ci: red` and demand a
        # spurious ci-override. Constant-name exclusion applies without the
        # Actions env vars (conftest scrubs them for every hook test).
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps([
            {"name": "genesis-merge-gate", "workflowName": None,
             "detailsUrl": "https://github.com/OWNER/REPO/runs/99",
             "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]))
        assert guard_module._pr_ci_status("1", repo="owner/repo") == ("green", [])

    def test_local_path_excludes_ambient_workflow_entries(self, guard_module, monkeypatch):
        # The constant workflow-name lane applies locally too: ambient runs of
        # the merge-gate workflow carry workflowName="merge-gate".
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps([
            {"name": "genesis-merge-gate", "workflowName": "merge-gate",
             "status": "IN_PROGRESS", "conclusion": None},
        ]))
        assert guard_module._pr_ci_status("1") == ("absent", [])

    def test_casefolded_workflow_match(self, guard_module, monkeypatch):
        # workflowName matching is case-insensitive, like the rest of the gate.
        self._actions(monkeypatch, workflow="Merge-Gate")
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps([
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "genesis-merge-gate", "workflowName": "merge-gate",
             "status": "IN_PROGRESS", "conclusion": None},
        ]))
        assert guard_module._pr_ci_status("1") == ("green", [])

    def test_api_check_run_filtered_by_job_name(self, guard_module, monkeypatch):
        # A check run published via the check-runs API carries NO workflowName —
        # it is identified by its NAME (= the job name). This is the
        # comment-triggered re-evaluation case: the previous API-published
        # FAILURE must not be inherited by its successor.
        self._actions(monkeypatch, workflow="other-wf")
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps([
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "genesis-merge-gate", "workflowName": None,
             "detailsUrl": "https://github.com/OWNER/REPO/runs/99",
             "status": "COMPLETED", "conclusion": "FAILURE"},
        ]))
        assert guard_module._pr_ci_status("1", repo="owner/repo") == ("green", [])

    def test_unrelated_same_named_check_is_not_filtered(self, guard_module, monkeypatch):
        # Name-based filtering keys on THIS job's name only — a different job's
        # checks still classify normally.
        self._actions(monkeypatch, job="genesis-merge-gate")
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps([
            {"name": "some-other-check", "workflowName": None,
             "status": "COMPLETED", "conclusion": "FAILURE"},
        ]))
        assert guard_module._pr_ci_status("1") == ("red", ["some-other-check"])

    def test_api_published_run_in_foreign_suite_is_filtered(self, guard_module, monkeypatch):
        # MEASURED on PR #1954: a `genesis-merge-gate` verdict published via the
        # check-runs API was attached to a check suite owned by a DIFFERENT
        # workflow ("Labeler") — GitHub assigns the suite, not the publisher, so
        # an API-published mirror can carry ANY workflowName. The name plus a
        # detailsUrl into this repo's run pages is the identity.
        self._actions(monkeypatch, workflow="merge-gate", job="genesis-merge-gate")
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps([
            {"name": "genesis-merge-gate", "workflowName": "Labeler",
             "detailsUrl": "https://github.com/OWNER/REPO/runs/105310955021",
             "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]))
        assert guard_module._pr_ci_status("1", repo="owner/repo") == ("green", [])

    def test_mirror_name_filtered_locally_under_any_workflow_name(self, guard_module, monkeypatch):
        # Same lane on the interactive path: an API-published mirror carrying a
        # foreign workflowName must not double-count as `ci: red`.
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps([
            {"name": "genesis-merge-gate", "workflowName": "Labeler",
             "detailsUrl": "https://github.com/OWNER/REPO/runs/105310955021",
             "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]))
        assert guard_module._pr_ci_status("1", repo="owner/repo") == ("green", [])

    def test_same_name_foreign_details_url_still_counts(self, guard_module, monkeypatch):
        # Name alone is not provenance: a same-named check whose detailsUrl
        # points at ANOTHER repo's run page is a real verdict and still blocks.
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps([
            {"name": "genesis-merge-gate", "workflowName": "Other",
             "detailsUrl": "https://github.com/OTHER/REPO/runs/42",
             "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]))
        assert guard_module._pr_ci_status("1", repo="owner/repo") == ("red", ["genesis-merge-gate"])

    def test_same_name_external_details_url_still_counts(self, guard_module, monkeypatch):
        # A same-named check from another app carries its own external
        # detailsUrl — not a mirror of this gate, still classifies.
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps([
            {"name": "genesis-merge-gate", "workflowName": None,
             "detailsUrl": "https://example.com/checks/42",
             "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]))
        assert guard_module._pr_ci_status("1", repo="owner/repo") == ("red", ["genesis-merge-gate"])

    def test_same_slug_non_github_host_still_counts(self, guard_module, monkeypatch):
        # Host is provenance too: a non-github.com URL whose PATH carries this
        # repo's slug must not be accepted as our mirror.
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps([
            {"name": "genesis-merge-gate", "workflowName": None,
             "detailsUrl": "https://evil.example.com/OWNER/REPO/runs/42",
             "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]))
        assert guard_module._pr_ci_status("1", repo="owner/repo") == ("red", ["genesis-merge-gate"])


class TestPrCiStatusRequiredWorkflows:
    """Required-CI-workflow identity (closes the #1484 P2 partial-rollup residual):
    a NON-empty rollup whose present checks are all green must still assert that every
    REQUIRED workflow (rollup ``workflowName``, config-driven, default ``CI``) actually
    contributed a verdict — otherwise a workflow-specific trigger drop (e.g. only a
    green CodeQL, the CI suite absent) reads green and merges an untested PR. Missing
    required workflow(s) → the new ``"incomplete"`` state, carrying the missing names."""

    @staticmethod
    def _set(monkeypatch, checks):
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps(checks))

    def test_codeql_only_is_incomplete(self, guard_module, monkeypatch):
        # THE Codex-P2 payload: a lone green CodeQL, the CI suite entirely absent.
        self._set(monkeypatch, [
            {"name": "Analyze (python)", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ])
        assert guard_module._pr_ci_status("1") == ("incomplete", ["CI"])

    def test_red_beats_incomplete(self, guard_module, monkeypatch):
        # A red check blocks as red even when the required workflow is ALSO missing —
        # red carries the more actionable verdict (and blocks regardless).
        self._set(monkeypatch, [
            {"name": "Analyze (python)", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "FAILURE"},
        ])
        assert guard_module._pr_ci_status("1") == ("red", ["Analyze (python)"])

    def test_pending_beats_incomplete(self, guard_module, monkeypatch):
        self._set(monkeypatch, [
            {"name": "Analyze (python)", "workflowName": "CodeQL", "status": "IN_PROGRESS", "conclusion": None},
        ])
        assert guard_module._pr_ci_status("1") == ("pending", ["Analyze (python)"])

    def test_required_present_only_as_skipped_is_incomplete(self, guard_module, monkeypatch):
        # A required suite whose every entry SKIPPED tested nothing — skipped entries
        # do not count as "ran". (On the canonical repo ci.yml has no paths filters,
        # so a fully-skipped suite is anomalous, and # ci-override is the escape.)
        self._set(monkeypatch, [
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SKIPPED"},
            {"name": "Analyze (python)", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ])
        assert guard_module._pr_ci_status("1") == ("incomplete", ["CI"])

    def test_statuscontext_only_is_incomplete(self, guard_module, monkeypatch):
        # Legacy StatusContexts have no workflowName and can never satisfy a required
        # workflow identity — fail-closed on the canonical (Actions-only) repo.
        self._set(monkeypatch, [{"context": "legacy-ci", "state": "SUCCESS"}])
        assert guard_module._pr_ci_status("1") == ("incomplete", ["CI"])

    def test_statuscontext_green_with_workflowname_does_not_vouch(
        self, guard_module, monkeypatch
    ):
        # Hardening (architect NOTE): a StatusContext-shaped green (state=SUCCESS)
        # gluing on a workflowName key must NOT satisfy the required identity — only
        # a CheckRun-shaped pass (conclusion=SUCCESS) vouches, by construction, not
        # merely because gh's current schema lacks the field on StatusContexts.
        self._set(monkeypatch, [{"context": "x", "state": "SUCCESS", "workflowName": "CI"}])
        assert guard_module._pr_ci_status("1") == ("incomplete", ["CI"])

    def test_match_is_case_insensitive(self, guard_module, monkeypatch):
        monkeypatch.setenv("_TEST_REQUIRED_CI_WORKFLOWS", "ci")
        self._set(monkeypatch, [
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ])
        assert guard_module._pr_ci_status("1") == ("green", [])

    def test_multi_required_one_missing_names_it(self, guard_module, monkeypatch):
        monkeypatch.setenv("_TEST_REQUIRED_CI_WORKFLOWS", "CI,CodeQL")
        self._set(monkeypatch, [
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ])
        assert guard_module._pr_ci_status("1") == ("incomplete", ["CodeQL"])

    def test_multi_required_all_present_is_green(self, guard_module, monkeypatch):
        monkeypatch.setenv("_TEST_REQUIRED_CI_WORKFLOWS", "CI,CodeQL")
        self._set(monkeypatch, [
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "Analyze (python)", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ])
        assert guard_module._pr_ci_status("1") == ("green", [])

    def test_blank_seam_falls_back_to_default(self, guard_module, monkeypatch):
        # "" parses to an empty list = invalid = fail CLOSED to the default ("CI").
        # There is deliberately NO disable value — an empty required set would turn
        # the identity check off entirely.
        monkeypatch.setenv("_TEST_REQUIRED_CI_WORKFLOWS", "")
        self._set(monkeypatch, [
            {"name": "Analyze (python)", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ])
        assert guard_module._pr_ci_status("1") == ("incomplete", ["CI"])

    def test_absent_still_wins_over_incomplete(self, guard_module, monkeypatch):
        # An EMPTY rollup is "absent" (zero checks), never "incomplete" (partial).
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", "[]")
        assert guard_module._pr_ci_status("1") == ("absent", [])


class TestRequiredCiWorkflowsConfig:
    """_required_ci_workflows(): config-driven required set, fail-CLOSED to the
    default ("CI") on ANY malformed/ambiguous input — mirroring
    _required_scheduled_review_kinds. These tests exercise the real file path, so
    they delete the seam and point HOME at a tmp dir."""

    @staticmethod
    def _with_yaml(monkeypatch, tmp_path, text: str | None):
        monkeypatch.delenv("_TEST_REQUIRED_CI_WORKFLOWS", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        if text is not None:
            cfg = tmp_path / ".genesis" / "config"
            cfg.mkdir(parents=True)
            (cfg / "genesis.yaml").write_text(text)

    def test_valid_config_replaces_default(self, guard_module, monkeypatch, tmp_path):
        self._with_yaml(monkeypatch, tmp_path, "merge_gate:\n  required_ci_workflows: [My Suite]\n")
        assert guard_module._required_ci_workflows() == ("My Suite",)

    def test_multiple_deduped_order_preserved(self, guard_module, monkeypatch, tmp_path):
        self._with_yaml(
            monkeypatch, tmp_path,
            "merge_gate:\n  required_ci_workflows: [CodeQL, CI, CodeQL]\n",
        )
        assert guard_module._required_ci_workflows() == ("CodeQL", "CI")

    def test_missing_file_falls_back_to_default(self, guard_module, monkeypatch, tmp_path):
        self._with_yaml(monkeypatch, tmp_path, None)
        assert guard_module._required_ci_workflows() == ("CI",)

    def test_missing_key_falls_back_to_default(self, guard_module, monkeypatch, tmp_path):
        self._with_yaml(monkeypatch, tmp_path, "merge_gate:\n  required_scheduled_reviews: [leaks]\n")
        assert guard_module._required_ci_workflows() == ("CI",)

    def test_empty_list_is_invalid_no_disable(self, guard_module, monkeypatch, tmp_path):
        # [] would DISABLE the identity check — fail closed to the default instead.
        self._with_yaml(monkeypatch, tmp_path, "merge_gate:\n  required_ci_workflows: []\n")
        assert guard_module._required_ci_workflows() == ("CI",)

    def test_non_list_is_invalid(self, guard_module, monkeypatch, tmp_path):
        self._with_yaml(monkeypatch, tmp_path, "merge_gate:\n  required_ci_workflows: CI\n")
        assert guard_module._required_ci_workflows() == ("CI",)

    def test_non_string_element_is_invalid(self, guard_module, monkeypatch, tmp_path):
        self._with_yaml(monkeypatch, tmp_path, "merge_gate:\n  required_ci_workflows: [123]\n")
        assert guard_module._required_ci_workflows() == ("CI",)

    def test_blank_element_is_invalid(self, guard_module, monkeypatch, tmp_path):
        self._with_yaml(monkeypatch, tmp_path, 'merge_gate:\n  required_ci_workflows: [" "]\n')
        assert guard_module._required_ci_workflows() == ("CI",)

    def test_duplicate_merge_gate_key_is_invalid(self, guard_module, monkeypatch, tmp_path):
        # yaml.safe_load keeps the LAST duplicate silently — the line-scan guard must
        # reject the ambiguous file rather than honor whichever copy wins.
        self._with_yaml(
            monkeypatch, tmp_path,
            "merge_gate:\n  required_ci_workflows: [CI]\n"
            "merge_gate:\n  required_ci_workflows: [Decoy]\n",
        )
        # yaml would honor the LAST copy ([Decoy]); fail-closed rejects the whole
        # ambiguous file and returns the DEFAULT instead — never the decoy.
        assert guard_module._required_ci_workflows() == ("CI",)

    def test_duplicate_workflows_key_is_invalid(self, guard_module, monkeypatch, tmp_path):
        self._with_yaml(
            monkeypatch, tmp_path,
            "merge_gate:\n  required_ci_workflows: [CI]\n  required_ci_workflows: [Decoy]\n",
        )
        assert guard_module._required_ci_workflows() == ("CI",)

    def test_seam_overrides_file(self, guard_module, monkeypatch, tmp_path):
        self._with_yaml(monkeypatch, tmp_path, "merge_gate:\n  required_ci_workflows: [FileSuite]\n")
        monkeypatch.setenv("_TEST_REQUIRED_CI_WORKFLOWS", "SeamSuite")
        assert guard_module._required_ci_workflows() == ("SeamSuite",)

    def test_discarded_declared_policy_prints_note(self, guard_module, monkeypatch, tmp_path, capsys):
        # Architect SHOULD-FIX: free-text config can EXPAND the required set, so a
        # silent fallback-to-default would NARROW a declared stricter policy with no
        # signal. A present-but-invalid key must say so on stderr.
        self._with_yaml(monkeypatch, tmp_path, "merge_gate:\n  required_ci_workflows: []\n")
        assert guard_module._required_ci_workflows() == ("CI",)
        assert "required_ci_workflows" in capsys.readouterr().err

    def test_key_absent_is_silent(self, guard_module, monkeypatch, tmp_path, capsys):
        # The normal install (no key configured) must NOT warn — the default is the
        # intended policy, not a substitution.
        self._with_yaml(monkeypatch, tmp_path, "merge_gate:\n  required_scheduled_reviews: [leaks]\n")
        assert guard_module._required_ci_workflows() == ("CI",)
        assert capsys.readouterr().err == ""

    def test_duplicate_key_prints_note(self, guard_module, monkeypatch, tmp_path, capsys):
        self._with_yaml(
            monkeypatch, tmp_path,
            "merge_gate:\n  required_ci_workflows: [CI]\n  required_ci_workflows: [Decoy]\n",
        )
        assert guard_module._required_ci_workflows() == ("CI",)
        assert "required_ci_workflows" in capsys.readouterr().err


class TestPrCiStatusCancelSibling:
    """Concurrency-cancel dedup. Since #2607 the rule is the more general NEWEST-RUN-PER-WORKFLOW rule in the
    SHARED `_newest_run_per_workflow`, which the leaks relief path also calls: per
    workflow, only the newest workflow run (run id parsed from detailsUrl) decides,
    and anything whose run cannot be established is kept. A superseded concurrency
    cancel comes from an OLDER run, so the fixtures that expect a drop now carry the
    run each entry came from (older run for the cancel, newer run for the success);
    their assertions are unchanged. Fixtures with no detailsUrl exercise the
    fail-closed side: nothing is dropped, so they stay red as before. No timestamp is
    consulted any more; completedAt values are left in place for realism."""

    @staticmethod
    def _set(monkeypatch, checks):
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps(checks))
        # Repo identity for the detailsUrl provenance check, so no live `gh` call.
        monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "acme/pub")

    def test_cancel_with_success_sibling_is_green(self, guard_module, monkeypatch):
        # The ec925917 incident: concurrency-cancelled CodeQL dups (older) + their
        # successful re-runs (newer, same name + workflowName). Must read green.
        # (Required-identity policy pinned to the fixture's actual workflow so the
        # incident payload stays byte-faithful — CodeQL-only was the real rollup.)
        monkeypatch.setenv("_TEST_REQUIRED_CI_WORKFLOWS", "CodeQL")
        self._set(monkeypatch, [
            {"name": "Analyze (python)", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "CANCELLED", "completedAt": "2026-08-21T10:00:00Z", "detailsUrl": "https://github.com/acme/pub/actions/runs/36000000001/job/1"},
            {"name": "Analyze (python)", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": "2026-08-21T10:05:00Z", "detailsUrl": "https://github.com/acme/pub/actions/runs/36000000002/job/2"},
            {"name": "Analyze (actions)", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "CANCELLED", "completedAt": "2026-08-21T10:00:00Z", "detailsUrl": "https://github.com/acme/pub/actions/runs/36000000001/job/1"},
            {"name": "Analyze (actions)", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": "2026-08-21T10:05:00Z", "detailsUrl": "https://github.com/acme/pub/actions/runs/36000000002/job/2"},
        ])
        assert guard_module._pr_ci_status("1") == ("green", [])

    def test_cancel_without_success_sibling_stays_red(self, guard_module, monkeypatch):
        # A genuine cancel with no same-identity success still blocks the merge.
        self._set(monkeypatch, [
            {"name": "Analyze", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "CANCELLED"},
            {"name": "lint", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ])
        assert guard_module._pr_ci_status("1") == ("red", ["Analyze"])

    def test_cross_workflow_same_name_does_not_drop(self, guard_module, monkeypatch):
        # SECURITY (HIGH lock): a newer run of a DIFFERENT workflow publishing a
        # same-NAME success must not mask a genuinely-cancelled required check.
        # Runs are grouped per workflowName, so this stays red. Both entries carry
        # run URLs (the decoy's run is newer), so a workflow-blind grouping would
        # drop the cancel and wrongly go green.
        self._set(monkeypatch, [
            {"name": "test-suite", "workflowName": "real-ci", "status": "COMPLETED", "conclusion": "CANCELLED", "completedAt": "2026-08-21T10:00:00Z", "detailsUrl": "https://github.com/acme/pub/actions/runs/36000000001/job/11"},
            {"name": "test-suite", "workflowName": "decoy", "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": "2026-08-21T10:05:00Z", "detailsUrl": "https://github.com/acme/pub/actions/runs/36000000002/job/12"},
        ])
        assert guard_module._pr_ci_status("1") == ("red", ["test-suite"])

    def test_cancel_without_workflowname_stays_red(self, guard_module, monkeypatch):
        # Fail-closed: a CANCELLED entry with no resolvable workflowName has no
        # identity, so even a later same-name SUCCESS cannot drop it — stays red.
        self._set(monkeypatch, [
            {"name": "x", "status": "COMPLETED", "conclusion": "CANCELLED", "completedAt": "2026-08-21T10:00:00Z"},
            {"name": "x", "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": "2026-08-21T10:05:00Z"},
        ])
        assert guard_module._pr_ci_status("1") == ("red", ["x"])

    def test_cancel_plus_inflight_rerun_never_green(self, guard_module, monkeypatch):
        # Cancel + an in-flight re-run of the same identity, no success yet → must
        # NOT read green (the re-run is still running; nothing has passed).
        self._set(monkeypatch, [
            {"name": "Analyze", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "CANCELLED"},
            {"name": "Analyze", "workflowName": "CodeQL", "status": "IN_PROGRESS", "conclusion": None},
        ])
        assert guard_module._pr_ci_status("1")[0] != "green"

    def test_cancel_sibling_does_not_launder_other_failure(self, guard_module, monkeypatch):
        # Dropping a cancelled-with-sibling must never hide a DIFFERENT check's
        # real failure — the core wrong-green guard.
        self._set(monkeypatch, [
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "CANCELLED", "completedAt": "2026-08-21T10:00:00Z", "detailsUrl": "https://github.com/acme/pub/actions/runs/36000000001/job/1"},
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": "2026-08-21T10:05:00Z", "detailsUrl": "https://github.com/acme/pub/actions/runs/36000000002/job/2"},
            {"name": "lint", "workflowName": "CI", "status": "COMPLETED", "conclusion": "FAILURE"},
        ])
        assert guard_module._pr_ci_status("1") == ("red", ["lint"])

    def test_timed_out_with_success_sibling_still_red(self, guard_module, monkeypatch):
        # No detailsUrl on either side: neither entry can be placed in a workflow
        # run, so under the #2607 newest-run rule nothing is dropped and TIMED_OUT
        # still blocks (fail closed). A TIMED_OUT in an older run superseded by a
        # newer run is covered in test_ci_failure_supersession.py.
        self._set(monkeypatch, [
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "TIMED_OUT"},
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ])
        assert guard_module._pr_ci_status("1") == ("red", ["test"])

    def test_statuscontext_success_does_not_drop_checkrun_cancel(self, guard_module, monkeypatch):
        # A legacy StatusContext SUCCESS (no workflowName) has no CheckRun identity
        # and is NOT a valid sibling for a CheckRun CANCELLED of the same name —
        # the cancel stays red (closes the cross-shape collision surface).
        self._set(monkeypatch, [
            {"context": "ci/legacy", "state": "SUCCESS"},
            {"name": "ci/legacy", "workflowName": "CI", "status": "COMPLETED", "conclusion": "CANCELLED"},
        ])
        assert guard_module._pr_ci_status("1") == ("red", ["ci/legacy"])

    def test_pending_preserved_when_sibling_dropped(self, guard_module, monkeypatch):
        # Dropping a cancelled-with-sibling must not swallow an UNRELATED pending
        # check — the merge still blocks on the in-flight one.
        self._set(monkeypatch, [
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "CANCELLED", "completedAt": "2026-08-21T10:00:00Z", "detailsUrl": "https://github.com/acme/pub/actions/runs/36000000001/job/1"},
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": "2026-08-21T10:05:00Z", "detailsUrl": "https://github.com/acme/pub/actions/runs/36000000002/job/2"},
            {"name": "deploy", "workflowName": "CI", "status": "IN_PROGRESS", "conclusion": None},
        ])
        assert guard_module._pr_ci_status("1") == ("pending", ["deploy"])

    def test_nameless_cancel_not_dropped_by_nameless_success(self, guard_module, monkeypatch):
        # Entries with no name/workflowName have no identity (_ci_identity → None)
        # and are excluded from the sibling set — a nameless SUCCESS can't license
        # dropping a nameless CANCELLED. Stays red (fail-safe over-block).
        self._set(monkeypatch, [
            {"status": "COMPLETED", "conclusion": "SUCCESS"},
            {"status": "COMPLETED", "conclusion": "CANCELLED"},
        ])
        assert guard_module._pr_ci_status("1") == ("red", ["check"])

    def test_success_then_cancel_on_unchanged_head_stays_red(self, guard_module, monkeypatch):
        # A job passed in an older run, then a NEWER run's attempt was CANCELLED.
        # The newest run never passed, so the older success is dropped and the
        # cancel stays red. Both entries carry run URLs so the newest-run rule is
        # what decides (a rule that let the older success win would go green).
        self._set(monkeypatch, [
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": "2026-08-21T10:00:00Z", "detailsUrl": "https://github.com/acme/pub/actions/runs/36000000001/job/11"},
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "CANCELLED", "completedAt": "2026-08-21T10:05:00Z", "detailsUrl": "https://github.com/acme/pub/actions/runs/36000000002/job/12"},
        ])
        assert guard_module._pr_ci_status("1") == ("red", ["test"])

    def test_cancel_without_a_run_id_stays_red(self, guard_module, monkeypatch):
        # Fail-closed: a CANCELLED entry with no detailsUrl cannot be placed in a
        # workflow run, so even a same-identity SUCCESS does not drop it — stays red.
        self._set(monkeypatch, [
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": "2026-08-21T10:05:00Z"},
            {"name": "test", "workflowName": "CI", "status": "COMPLETED", "conclusion": "CANCELLED"},
        ])
        assert guard_module._pr_ci_status("1") == ("red", ["test"])


class TestCiOverrideSigil:
    """The `# ci-override` sigil is quote-aware and (at the call site) bound to
    the merge segment — it cannot be spoofed from a quoted --body or a chained
    command. This is the BLOCKER the reviewer caught in the first draft."""

    def test_trailing_comment_accepted(self, guard_module):
        assert has_trailing_override("gh pr merge 5 --squash --admin  # ci-override", "ci-override")

    def test_absent(self, guard_module):
        assert not has_trailing_override("gh pr merge 5 --squash --admin", "ci-override")

    def test_review_override_is_not_ci_override(self, guard_module):
        assert not has_trailing_override(
            "gh pr merge 5 --squash --admin  # review-override", "ci-override"
        )

    def test_sigil_in_quoted_body_rejected(self, guard_module):
        # No real '#' comment — sigil is just text inside --body.
        assert not has_trailing_override(
            'gh pr merge 5 --admin --body "flaky, see ci-override note"', "ci-override"
        )

    def test_hash_sigil_inside_quotes_rejected(self, guard_module):
        # A literal '# ci-override' buried INSIDE quotes must not count.
        assert not has_trailing_override(
            'gh pr merge 5 --admin --body "x # ci-override"', "ci-override"
        )

    def test_not_bound_to_other_segment(self, guard_module):
        # Sigil on another segment must not waive the merge segment. The merge
        # sits on its own line: after "# ci-override" bash reads the rest of
        # that line as comment, so "&& gh pr merge" there never runs.
        segs = analyze("git commit -m wip  # ci-override\ngh pr merge 5 --squash --admin")
        merge = [s for s in segs if gh_pr_subcommand(s.argv) == "merge"][0]
        assert not has_trailing_override(merge.raw, "ci-override")

    def test_default_sigil_review_override_unchanged(self, guard_module):
        assert has_trailing_override("gh pr merge 5 --admin  # review-override")


class TestCiGateEndToEnd:
    """The gate actually returns exit 2 through main() on red CI — closes the
    'mechanism present but not reached' gap the reviewer flagged."""

    def _payload(self, cmd):
        return {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
        }

    def _patch_merge_ok(self, guard_module, monkeypatch):
        # The gate functions gained a `repo` kwarg (cross-repo --repo threading);
        # the fakes accept it (and ignore it) so the signatures still match.
        monkeypatch.setattr(guard_module, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setattr(
            guard_module,
            "_check_pr_review_findings",
            lambda n, force=False, repo=None: (False, ""),
        )
        monkeypatch.setattr(
            guard_module,
            "_check_inline_review_findings",
            lambda n, force=False, repo=None, uncounted_out=None, head=None: (False, ""),
        )
        # The Codex review-freshness gate (PR #1366) is a real network check —
        # mock it pass-through so this suite stays offline-hermetic. Every pass
        # names a head since #5028b-2; the binding to it has its own tests.
        monkeypatch.setattr(
            guard_module,
            "_check_codex_reviewed_head",
            lambda n, force=False, repo=None, **kw: (False, "", "h" * 40),
        )
        monkeypatch.setattr(guard_module, "_require_match_head", lambda *a, **k: None)
        # Base-branch invariant (PR #1366) also makes real gh calls — mock it
        # pass-through so this suite stays offline-hermetic.
        monkeypatch.setattr(
            guard_module,
            "_check_base_is_default",
            lambda n, force=False, repo=None: (False, ""),
        )
        # Scheduled-Claude-review gate is a real network check too — pass-through.
        monkeypatch.setattr(
            guard_module,
            "_check_scheduled_claude_reviewed_head",
            lambda n, head=None, repo=None, force=False, strict=False: None,
        )
        # The pin-receipt gate is downstream too. Without this it runs for real
        # against the cwd repo's PR — whose tree predates scripts/lib/cc_version.sh,
        # so the read is a genuine 404 and the gate correctly BLOCKS, which has
        # nothing to do with the invariant under test here.
        monkeypatch.setattr(guard_module, "_check_pin_receipts", lambda n, repo=None: (False, ""))

    def test_red_ci_blocks_exit_2(self, guard_module, monkeypatch, capsys):
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP", json.dumps([{"name": "test", "conclusion": "FAILURE"}])
        )
        self._patch_merge_ok(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module,
            "read_payload",
            lambda: self._payload("gh pr merge 5 --squash --admin"),
        )
        rc = guard_module.main()
        assert rc == 2
        assert "CI is RED" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("verified", "command", "want"),
        [
            ("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "gh pr merge 5 --squash --admin --match-head-commit bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"),
            (
                "cccccccccccccccccccccccccccccccccccccccc",
                "gh pr merge 5 --squash --admin --match-head-commit cccccccccccccccccccccccccccccccccccccccc  # stale-review-override",
                "cccccccccccccccccccccccccccccccccccccccc",
            ),
        ],
    )
    def test_the_floor_fix_check_gets_the_bound_head(
        self, guard_module, monkeypatch, verified, command, want
    ):
        """#5000: the fix check runs against the head the merge is bound to, which
        since #5028b-2 is the verified head on every route, the stale-review
        override included."""
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([{"name": "test", "workflowName": "CI", "conclusion": "SUCCESS"}]),
        )
        self._patch_merge_ok(guard_module, monkeypatch)
        seen = []
        monkeypatch.setattr(
            guard_module,
            "_check_inline_review_findings",
            lambda n, force=False, repo=None, uncounted_out=None, head=None: seen.append(head)
            or (False, ""),
        )
        monkeypatch.setattr(
            guard_module,
            "_check_codex_reviewed_head",
            lambda n, force=False, repo=None, **kw: (False, "", verified),
        )
        monkeypatch.setattr(guard_module, "read_payload", lambda: self._payload(command))
        guard_module.main()
        assert seen == [want]

    def test_a_freshness_pass_with_no_head_blocks_as_a_gate_defect(
        self, guard_module, monkeypatch, capsys
    ):
        """#5028b-2: every passing route returns the head it judged, so the binder is
        unconditional; a pass that names none blocks rather than merging unbound."""
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([{"name": "test", "workflowName": "CI", "conclusion": "SUCCESS"}]),
        )
        self._patch_merge_ok(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module,
            "_check_codex_reviewed_head",
            lambda n, force=False, repo=None, **kw: (False, "", None),
        )
        monkeypatch.setattr(
            guard_module,
            "read_payload",
            lambda: self._payload("gh pr merge 5 --squash --admin  # stale-review-override"),
        )
        assert guard_module.main() == 2
        assert "a gate defect" in capsys.readouterr().err

    def test_red_ci_with_override_allowed(self, guard_module, monkeypatch):
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP", json.dumps([{"name": "test", "conclusion": "FAILURE"}])
        )
        self._patch_merge_ok(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module,
            "read_payload",
            lambda: self._payload("gh pr merge 5 --squash --admin  # ci-override"),
        )
        assert guard_module.main() == 0

    def test_pending_ci_blocks(self, guard_module, monkeypatch):
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([{"name": "test", "status": "IN_PROGRESS"}]),
        )
        self._patch_merge_ok(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module,
            "read_payload",
            lambda: self._payload("gh pr merge 5 --squash --admin"),
        )
        assert guard_module.main() == 2

    def test_green_ci_allowed(self, guard_module, monkeypatch):
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([{"name": "test", "workflowName": "CI", "conclusion": "SUCCESS"}]),
        )
        self._patch_merge_ok(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module,
            "read_payload",
            lambda: self._payload("gh pr merge 5 --squash --admin"),
        )
        assert guard_module.main() == 0

    def test_incomplete_ci_blocks_exit_2(self, guard_module, monkeypatch, capsys):
        # The #1484-P2 payload end-to-end: a lone green CodeQL (CI suite missing)
        # must BLOCK the merge, naming the missing required workflow. Canonical
        # scoping engages because an unresolved merge repo fails CLOSED.
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([
                {"name": "Analyze (python)", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ]),
        )
        self._patch_merge_ok(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module,
            "read_payload",
            lambda: self._payload("gh pr merge 5 --squash --admin"),
        )
        rc = guard_module.main()
        err = capsys.readouterr().err
        assert rc == 2
        assert "required CI workflow" in err
        assert "CI" in err  # the missing workflow is named

    def test_incomplete_ci_with_override_allowed(self, guard_module, monkeypatch, capsys):
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([
                {"name": "Analyze (python)", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ]),
        )
        self._patch_merge_ok(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module,
            "read_payload",
            lambda: self._payload("gh pr merge 5 --squash --admin  # ci-override"),
        )
        assert guard_module.main() == 0
        assert "consciously accepted" in capsys.readouterr().err

    def test_incomplete_ci_off_canonical_fails_open(self, guard_module, monkeypatch):
        # Off the canonical repo the identity check must NOT block — another repo's
        # CI may legitimately be named differently (or not exist at all).
        monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", "owner/canonical-repo")
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([
                {"name": "Analyze (python)", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ]),
        )
        self._patch_merge_ok(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module,
            "read_payload",
            lambda: self._payload(
                "gh pr merge 5 --repo octo/other-repo --squash --admin"
            ),
        )
        assert guard_module.main() == 0


class TestCiStatusUnfinishedStates:
    """Full enumeration of GitHub's status/conclusion/state domains — no
    unenumerated value may read green: ANY non-terminal status ⇒ pending; an
    unrecognized *terminal* conclusion (e.g. STALE, or a value GitHub adds later)
    ⇒ red (fail-closed); a legacy EXPECTED context ⇒ pending. A null conclusion on
    a COMPLETED run is genuine no-verdict data and stays a benign ignore."""

    @staticmethod
    def _set(monkeypatch, checks):
        monkeypatch.setenv("_TEST_GH_CI_ROLLUP", json.dumps(checks))

    def test_pending_status_is_pending(self, guard_module, monkeypatch):
        self._set(monkeypatch, [
            {"name": "test", "status": "PENDING"},
            {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ])
        assert guard_module._pr_ci_status("1") == ("pending", ["test"])

    def test_waiting_requested_new_states_are_pending(self, guard_module, monkeypatch):
        for st in ("WAITING", "REQUESTED", "SOME_NEW_STATE"):
            self._set(monkeypatch, [{"name": "test", "status": st}])
            assert guard_module._pr_ci_status("1")[0] == "pending", st

    def test_completed_null_conclusion_not_pending(self, guard_module, monkeypatch):
        self._set(monkeypatch, [
            {"name": "test", "status": "COMPLETED", "conclusion": None},
            {"name": "lint", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ])
        assert guard_module._pr_ci_status("1") == ("green", [])

    def test_stale_conclusion_is_red(self, guard_module, monkeypatch):
        # STALE = a superseded/outdated run (GitHub's own term) — NOT a pass. On a
        # gate that forces --admin (sole CI enforcement) it must block, not read
        # green. Under the prior code this silently ignored → green.
        self._set(monkeypatch, [
            {"name": "Analyze (python)", "workflowName": "CodeQL", "status": "COMPLETED", "conclusion": "STALE"},
        ])
        assert guard_module._pr_ci_status("1") == ("red", ["Analyze (python)"])

    def test_stale_mixed_with_success_still_red(self, guard_module, monkeypatch):
        self._set(monkeypatch, [
            {"name": "codeql", "status": "COMPLETED", "conclusion": "STALE"},
            {"name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ])
        assert guard_module._pr_ci_status("1") == ("red", ["codeql"])

    def test_unrecognized_terminal_conclusion_fails_closed_red(self, guard_module, monkeypatch):
        # A COMPLETED run with a conclusion GitHub adds later must fail closed to
        # red, never silently ignore (the class root cause behind the STALE gap).
        self._set(monkeypatch, [{"name": "test", "status": "COMPLETED", "conclusion": "SOME_FUTURE_VERDICT"}])
        assert guard_module._pr_ci_status("1") == ("red", ["test"])

    def test_expected_statuscontext_is_pending(self, guard_module, monkeypatch):
        # A legacy StatusContext EXPECTED (a required context that hasn't reported
        # yet) must read pending, not fall through to unknown (which callers treat
        # as non-blocking).
        self._set(monkeypatch, [{"context": "ci/required", "state": "EXPECTED"}])
        assert guard_module._pr_ci_status("1") == ("pending", ["ci/required"])


class TestMergeableAllowlist:
    """F2: the mergeability gate is an ALLOWLIST — block unless status is a
    definite MERGEABLE. The old `== UNKNOWN` check let None/'' (a FAILED query;
    _check_mergeable fails OPEN to None) sail through and merge. Both the
    enforcement arm and the report close this."""

    def _payload(self, cmd):
        return {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
        }

    def _patch_downstream(self, guard_module, monkeypatch):
        # Everything AFTER mergeability passes, so only mergeability decides.
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([{"name": "test", "workflowName": "CI", "conclusion": "SUCCESS"}]),
        )
        for name in ("_check_pr_review_findings", "_check_inline_review_findings"):
            monkeypatch.setattr(guard_module, name, lambda n, force=False, repo=None, uncounted_out=None, head=None: (False, ""))
        monkeypatch.setattr(
            guard_module, "_check_base_is_default", lambda n, force=False, repo=None: (False, "")
        )
        # Every freshness pass names a head (#5028b-2); the binding has its own tests.
        monkeypatch.setattr(
            guard_module,
            "_check_codex_reviewed_head",
            lambda n, force=False, repo=None, **kw: (False, "", "h" * 40),
        )
        monkeypatch.setattr(guard_module, "_require_match_head", lambda *a, **k: None)
        monkeypatch.setattr(
            guard_module,
            "_check_scheduled_claude_reviewed_head",
            lambda n, head=None, repo=None, force=False, strict=False: None,
        )
        # The pin-receipt gate is downstream too. Without this it runs for real
        # against the cwd repo's PR — whose tree predates scripts/lib/cc_version.sh,
        # so the read is a genuine 404 and the gate correctly BLOCKS, which has
        # nothing to do with the invariant under test here.
        monkeypatch.setattr(guard_module, "_check_pin_receipts", lambda n, repo=None: (False, ""))

    @pytest.mark.parametrize("bad", [None, "", "UNKNOWN", "SOMETHING_NEW"])
    def test_non_mergeable_blocks(self, guard_module, monkeypatch, bad):
        monkeypatch.setattr(guard_module, "_check_mergeable", lambda n, repo=None: bad)
        self._patch_downstream(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module, "read_payload", lambda: self._payload("gh pr merge 5 --squash --admin")
        )
        assert guard_module.main() == 2

    def test_conflicting_blocks_with_specific_message(self, guard_module, monkeypatch, capsys):
        monkeypatch.setattr(guard_module, "_check_mergeable", lambda n, repo=None: "CONFLICTING")
        self._patch_downstream(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module, "read_payload", lambda: self._payload("gh pr merge 5 --squash --admin")
        )
        assert guard_module.main() == 2
        assert "merge conflicts" in capsys.readouterr().err

    def test_mergeable_passes(self, guard_module, monkeypatch):
        monkeypatch.setattr(guard_module, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        self._patch_downstream(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module, "read_payload", lambda: self._payload("gh pr merge 5 --squash --admin")
        )
        assert guard_module.main() == 0

    def test_report_counts_none_as_failure(self, guard_module, monkeypatch, capsys):
        monkeypatch.setattr(guard_module, "_check_mergeable", lambda n, repo=None: None)
        monkeypatch.setattr(guard_module, "_pr_ci_status", lambda n, repo=None: ("green", []))
        monkeypatch.setattr(
            guard_module, "_check_base_is_default", lambda n, force=False, repo=None: (False, "")
        )
        monkeypatch.setattr(
            guard_module,
            "_check_codex_reviewed_head",
            lambda n, force=False, repo=None: (False, "", None),
        )
        for name in ("_check_pr_review_findings", "_check_inline_review_findings"):
            monkeypatch.setattr(guard_module, name, lambda n, repo=None, strict=False, uncounted_out=None, head=None: (False, ""))
        assert guard_module.check_pr_report("5") == 1
        assert "would block" in capsys.readouterr().out


class TestRepoDerivationGate:
    """F3: a bare (no --repo) merge is gated against the repo gh will ACTUALLY
    target — derived from the merge's effective cwd — not the hook process's cwd.
    Fail-closed when that cwd is ambiguous or gh can't resolve a repo there."""

    def _payload(self, cmd, cwd=None):
        p = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}}
        if cwd is not None:
            p["cwd"] = cwd
        return p

    def _patch_ok(self, guard_module, monkeypatch):
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([{"name": "test", "workflowName": "CI", "conclusion": "SUCCESS"}]),
        )
        monkeypatch.setattr(guard_module, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        for name in ("_check_pr_review_findings", "_check_inline_review_findings"):
            monkeypatch.setattr(guard_module, name, lambda n, force=False, repo=None, uncounted_out=None, head=None: (False, ""))
        monkeypatch.setattr(
            guard_module, "_check_base_is_default", lambda n, force=False, repo=None: (False, "")
        )
        # Every freshness pass names a head (#5028b-2); the binding has its own tests.
        monkeypatch.setattr(
            guard_module,
            "_check_codex_reviewed_head",
            lambda n, force=False, repo=None, **kw: (False, "", "h" * 40),
        )
        monkeypatch.setattr(guard_module, "_require_match_head", lambda *a, **k: None)
        monkeypatch.setattr(
            guard_module,
            "_check_scheduled_claude_reviewed_head",
            lambda n, head=None, repo=None, force=False, strict=False: None,
        )
        # The pin-receipt gate is downstream too. Without this it runs for real
        # against the cwd repo's PR — whose tree predates scripts/lib/cc_version.sh,
        # so the read is a genuine 404 and the gate correctly BLOCKS, which has
        # nothing to do with the invariant under test here.
        monkeypatch.setattr(guard_module, "_check_pin_receipts", lambda n, repo=None: (False, ""))

    def test_derived_repo_threads_into_gates(self, guard_module, monkeypatch):
        seen = {}
        monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "octo/other")
        self._patch_ok(guard_module, monkeypatch)

        def rec_mergeable(n, repo=None):
            seen["repo"] = repo
            return "MERGEABLE"

        monkeypatch.setattr(guard_module, "_check_mergeable", rec_mergeable)
        monkeypatch.setattr(
            guard_module,
            "read_payload",
            lambda: self._payload("gh pr merge 5 --squash --admin", cwd="/some/other/checkout"),
        )
        assert guard_module.main() == 0
        assert seen["repo"] == "octo/other"

    def test_explicit_repo_skips_derivation(self, guard_module, monkeypatch):
        seen = {}
        # Seam would derive octo/other, but --repo must win (no derivation).
        monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "octo/other")
        self._patch_ok(guard_module, monkeypatch)

        def rec_mergeable(n, repo=None):
            seen["repo"] = repo
            return "MERGEABLE"

        monkeypatch.setattr(guard_module, "_check_mergeable", rec_mergeable)
        monkeypatch.setattr(
            guard_module,
            "read_payload",
            lambda: self._payload(
                "gh pr merge 5 --repo real/repo --squash --admin", cwd="/some/other/checkout"
            ),
        )
        assert guard_module.main() == 0
        assert seen["repo"] == "real/repo"

    def test_unresolvable_cwd_repo_blocks(self, guard_module, monkeypatch):
        # cwd resolves but gh can't name a repo there (seam empty) → fail-closed.
        monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "")
        self._patch_ok(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module,
            "read_payload",
            lambda: self._payload("gh pr merge 5 --squash --admin", cwd="/not/a/repo"),
        )
        assert guard_module.main() == 2

    def test_ambiguous_cd_blocks(self, guard_module, monkeypatch):
        # A `cd` to an unresolvable target (shell var) → _CWD_UNKNOWN → fail-closed,
        # even though a derivation seam is set.
        monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "octo/other")
        self._patch_ok(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module,
            "read_payload",
            lambda: self._payload("cd $HOME && gh pr merge 5 --squash --admin", cwd="/repo"),
        )
        assert guard_module.main() == 2

    def test_numberless_merge_threads_derived_cwd_to_resolver(self, guard_module, monkeypatch):
        # Regression (architect audit, round 5): F3 derives an explicit repo for a
        # numberless merge; _resolve_pr_number must get the DERIVED cwd so the
        # branch PR still resolves (an explicit --repo would error). Without the
        # cwd thread, a numberless `gh pr merge` that worked pre-F3 would block.
        seen = {}
        monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "octo/other")
        self._patch_ok(guard_module, monkeypatch)

        def rec_resolve(cmd, repo=None, cwd=None):
            seen["repo"] = repo
            seen["cwd"] = cwd
            return "5"

        monkeypatch.setattr(guard_module, "_resolve_pr_number", rec_resolve)
        monkeypatch.setattr(
            guard_module,
            "read_payload",
            lambda: self._payload("gh pr merge --squash --admin", cwd="/some/other/checkout"),
        )
        assert guard_module.main() == 0
        assert seen["repo"] == "octo/other"
        assert seen["cwd"] == "/some/other/checkout"

    def test_no_cwd_info_keeps_cwd_behavior(self, guard_module, monkeypatch):
        # Payload without cwd (older CC / test harness): nothing to derive from →
        # merge_repo stays None (today's cwd-based behavior), NOT a block.
        seen = {}
        monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "octo/other")
        self._patch_ok(guard_module, monkeypatch)

        def rec_mergeable(n, repo=None):
            seen["repo"] = repo
            return "MERGEABLE"

        monkeypatch.setattr(guard_module, "_check_mergeable", rec_mergeable)
        monkeypatch.setattr(
            guard_module, "read_payload", lambda: self._payload("gh pr merge 5 --squash --admin")
        )
        assert guard_module.main() == 0
        assert seen["repo"] is None  # not derived → cwd repo (unchanged behavior)


class TestUnreadableScanFailsClosed:
    """PR #1434: a finding scan that could not be READ (gh error/timeout/malformed)
    or completed (clipped budget) ALWAYS fails CLOSED — it blocks a merge and shows as
    a failure line in the report. The old fail-OPEN merge path (a silent pass) was the
    CRITICAL. An EMPTY result read COMPLETELY (Codex quota / no comments) stays clean."""

    def test_body_error_fails_closed(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="x"),
        ):
            block, msg = guard_module._check_pr_review_findings("1")
        assert block is True and "unreadable" in msg.lower()

    def test_body_empty_is_clean(self, guard_module):
        # Empty (quota / no comments) is NOT an error — a complete empty read is clean.
        # Under `--paginate --jq '.[] | {…}'` gh emits nothing (not "[]") for
        # zero comments, so the empty output is an empty string.
        with patch.object(
            guard_module.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=""),
        ):
            block, _ = guard_module._check_pr_review_findings("1")
        assert block is False

    def test_inline_error_fails_closed(self, guard_module):
        with patch.object(
            guard_module.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="x"),
        ):
            block, msg = guard_module._check_inline_review_findings("1")
        assert block is True and "unreadable" in msg.lower()

    def test_report_counts_unreadable_scan_as_failure(self, guard_module, monkeypatch, capsys):
        # The canonical report must not print "all gates pass" when a scan errored.
        monkeypatch.setattr(guard_module, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setattr(guard_module, "_pr_ci_status", lambda n, repo=None: ("green", []))
        monkeypatch.setattr(
            guard_module, "_check_base_is_default", lambda n, force=False, repo=None: (False, "")
        )
        monkeypatch.setattr(
            guard_module,
            "_check_codex_reviewed_head",
            lambda n, force=False, repo=None: (False, "", "h"),
        )
        # Body scan unreadable → block (fail-closed); inline clean.
        monkeypatch.setattr(
            guard_module,
            "_check_pr_review_findings",
            lambda n, repo=None: (True, "could not read review-body comments"),
        )
        monkeypatch.setattr(
            guard_module,
            "_check_inline_review_findings",
            lambda n, repo=None, uncounted_out=None, head=None: (False, ""),
        )
        assert guard_module.check_pr_report("5") == 1
        out = capsys.readouterr().out
        assert "would block" in out and "all gates pass" not in out


class TestGateOrdering:
    """F1: Codex freshness must be established BEFORE the finding scans.

    If a review is published between the finding scans and the freshness check,
    its matching commit_id passes freshness while any P1 comments published with
    it were never scanned — the merge proceeds with unread findings. Ordering:
    mergeable → CI → base-invariant → freshness → body findings → inline findings.
    """

    def _payload(self, cmd):
        return {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
        }

    def test_freshness_precedes_finding_scans(self, guard_module, monkeypatch):
        calls: list[str] = []
        monkeypatch.setattr(guard_module, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([{"name": "test", "workflowName": "CI", "conclusion": "SUCCESS"}]),
        )
        monkeypatch.setattr(
            guard_module,
            "_check_base_is_default",
            lambda n, force=False, repo=None: (calls.append("base"), (False, ""))[1],
        )
        monkeypatch.setattr(
            guard_module,
            "_check_codex_reviewed_head",
            lambda n, force=False, repo=None, **kw: (
                calls.append("freshness"),
                (False, "", "h" * 40),
            )[1],
        )
        monkeypatch.setattr(
            guard_module,
            "_check_scheduled_claude_reviewed_head",
            lambda n, head=None, repo=None, force=False, strict=False: (
                calls.append("scheduled"),
                None,
            )[1],
        )
        # Downstream of the ordering under test, and it would otherwise run live
        # against a PR whose tree predates scripts/lib/cc_version.sh (a real 404).
        monkeypatch.setattr(guard_module, "_check_pin_receipts", lambda n, repo=None: (False, ""))
        monkeypatch.setattr(
            guard_module,
            "_check_pr_review_findings",
            lambda n, force=False, repo=None: (calls.append("body"), (False, ""))[1],
        )
        monkeypatch.setattr(
            guard_module,
            "_check_inline_review_findings",
            lambda n, force=False, repo=None, uncounted_out=None, head=None: (calls.append("inline"), (False, ""))[1],
        )
        monkeypatch.setattr(
            guard_module,
            "read_payload",
            lambda: self._payload(f"gh pr merge 5 --squash --admin --match-head-commit {'h' * 40}"),
        )
        assert guard_module.main() == 0
        assert "freshness" in calls and "body" in calls and "inline" in calls
        assert calls.index("freshness") < calls.index("body")
        assert calls.index("freshness") < calls.index("inline")

    def test_report_freshness_precedes_finding_scans(self, guard_module, monkeypatch, capsys):
        calls: list[str] = []
        monkeypatch.setattr(guard_module, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setattr(guard_module, "_pr_ci_status", lambda n, repo=None: ("green", []))
        monkeypatch.setattr(
            guard_module,
            "_check_base_is_default",
            lambda n, force=False, repo=None: (calls.append("base"), (False, ""))[1],
        )
        monkeypatch.setattr(
            guard_module,
            "_check_codex_reviewed_head",
            lambda n, force=False, repo=None: (calls.append("freshness"), (False, "", "h"))[1],
        )
        monkeypatch.setattr(
            guard_module,
            "_check_pr_review_findings",
            lambda n, repo=None: (calls.append("body"), (False, ""))[1],
        )
        monkeypatch.setattr(
            guard_module,
            "_check_inline_review_findings",
            lambda n, repo=None, uncounted_out=None, head=None: (calls.append("inline"), (False, ""))[1],
        )
        guard_module.check_pr_report("5")
        assert calls.index("freshness") < calls.index("body")
        assert calls.index("freshness") < calls.index("inline")


class TestLowBFreshnessBackstop:
    """PR #1434 LOW-b (verify-only): the review-body reverse-walk can fall through a
    non-verdict newest comment to an OLDER stale CLEAN verdict and report clean. That is
    NOT sufficient to authorize a merge on its own — the freshness gate
    (_check_codex_reviewed_head) independently requires a CURRENT review at HEAD and runs
    BEFORE the finding scans. So a stale-clean body scan cannot smuggle a merge past a
    head with no current review: freshness blocks first. This test pins that backstop."""

    def _payload(self, cmd):
        return {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
        }

    def test_stale_clean_body_scan_blocked_by_freshness(self, guard_module, monkeypatch):
        reached = {"body": False}
        monkeypatch.setattr(guard_module, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([{"name": "test", "workflowName": "CI", "conclusion": "SUCCESS"}]),
        )
        monkeypatch.setattr(
            guard_module, "_check_base_is_default", lambda n, force=False, repo=None: (False, "")
        )
        # Freshness FAILS: no current Codex review at head (the realistic stale-head case).
        monkeypatch.setattr(
            guard_module,
            "_check_codex_reviewed_head",
            lambda n, force=False, repo=None: (True, "no current review at head", None),
        )
        # Body scan WOULD return stale-clean — but must never be reached / never decisive.
        def _body(n, force=False, repo=None):
            reached["body"] = True
            return (False, "")
        monkeypatch.setattr(guard_module, "_check_pr_review_findings", _body)
        monkeypatch.setattr(
            guard_module, "read_payload", lambda: self._payload("gh pr merge 5 --squash --admin")
        )
        # Merge is BLOCKED by freshness, despite the body scan being clean.
        assert guard_module.main() == 2
        assert reached["body"] is False  # freshness gated first — stale-clean never decided it


class TestMultiMergeBlocked:
    """P2 fix: multiple merge segments (or merge+push) in one command are blocked
    — the CI/review gates only inspect the first, so a second could smuggle past."""

    def test_two_merges_blocked(self):
        res = _run_guard("gh pr merge 1 --squash --admin && gh pr merge 2 --squash --admin")
        assert res.returncode == 2
        assert "multiple publish/merge" in res.stderr

    def test_merge_plus_push_blocked(self):
        res = _run_guard("gh pr merge 1 --squash --admin && git push origin x")
        assert res.returncode == 2

    def test_single_merge_not_tripped_by_multi_guard(self):
        res = _run_guard("gh pr merge 1 --squash --admin")
        assert "multiple publish/merge" not in res.stderr


_NEL = "\u0085"  # Unicode NEL: splitlines() breaks on it, split("\n") does not


def _cp(rows, rc=0):
    """A CompletedProcess whose stdout is JSONL of the given already-serialized rows."""
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout="\n".join(rows), stderr="")


class TestFetchCommentsPaged:
    """The shared paginated comment-fetch primitive (_fetch_comments_paged):
    accumulates pages, distinguishes first-page vs later-page failure, is NEL-safe,
    and drops non-dict lines (Codex A: P1b partial-read + P2 NEL/non-dict)."""

    def test_accumulates_across_pages_until_short_page(self, guard_module):
        p1 = [json.dumps({"login": "a", "body": f"c{i}"}) for i in range(100)]  # full → fetch p2
        p2 = [json.dumps({"login": "a", "body": f"d{i}"}) for i in range(50)]   # short → last
        with patch.object(guard_module.subprocess, "run", side_effect=[_cp(p1), _cp(p2)]):
            objs, complete = guard_module._fetch_comments_paged("issues/1/comments", "1", None, ".[]")
        assert len(objs) == 150
        assert complete is True

    def test_first_page_error_returns_none_incomplete(self, guard_module):
        with patch.object(guard_module.subprocess, "run", return_value=_cp([], rc=1)):
            objs, complete = guard_module._fetch_comments_paged("issues/1/comments", "1", None, ".[]")
        assert objs is None and complete is False

    def test_first_page_exception_returns_none_incomplete(self, guard_module):
        with patch.object(guard_module.subprocess, "run",
                          side_effect=subprocess.TimeoutExpired(cmd="gh", timeout=8)):
            objs, complete = guard_module._fetch_comments_paged("issues/1/comments", "1", None, ".[]")
        assert objs is None and complete is False

    def test_later_page_failure_keeps_accumulated_but_incomplete(self, guard_module):
        p1 = [json.dumps({"login": "a", "body": f"c{i}"}) for i in range(100)]
        with patch.object(guard_module.subprocess, "run",
                          side_effect=[_cp(p1), subprocess.TimeoutExpired(cmd="gh", timeout=8)]):
            objs, complete = guard_module._fetch_comments_paged("issues/1/comments", "1", None, ".[]")
        assert len(objs) == 100 and complete is False

    def test_nel_inside_body_does_not_fragment(self, guard_module):
        # A raw U+0085 (NEL) inside a JSON string must NOT split the JSONL line
        # (splitlines would → both fragments fail json.loads → the comment is lost).
        line = json.dumps({"login": "a", "body": "head" + _NEL + "tail"}, ensure_ascii=False)
        assert "" + _NEL + "" in line  # the raw NEL is present in the emitted line
        with patch.object(guard_module.subprocess, "run", return_value=_cp([line])):
            objs, complete = guard_module._fetch_comments_paged("issues/1/comments", "1", None, ".[]")
        assert len(objs) == 1 and objs[0]["body"] == "head" + _NEL + "tail" and complete is True

    def test_non_dict_lines_dropped(self, guard_module):
        rows = [json.dumps({"login": "a", "body": "ok"}), json.dumps("bare string"), json.dumps(42)]
        with patch.object(guard_module.subprocess, "run", return_value=_cp(rows)):
            objs, complete = guard_module._fetch_comments_paged("issues/1/comments", "1", None, ".[]")
        assert objs == [{"login": "a", "body": "ok"}] and complete is True

    def test_out_of_budget_before_page1_blocks_without_calling_gh(self, guard_module, monkeypatch):
        # HIGH (PR #1434): an already-expired merge deadline stops the loop BEFORE any gh
        # call — page 1 → (None, incomplete) → caller fails closed. No unbounded gh spawns.
        monkeypatch.setattr(guard_module, "_merge_deadline", guard_module.time.monotonic() - 1.0)
        with patch.object(guard_module.subprocess, "run") as run_mock:
            objs, complete = guard_module._fetch_comments_paged("issues/1/comments", "1", None, ".[]")
        assert objs is None and complete is False
        run_mock.assert_not_called()

    def test_budget_exhausted_mid_flood_stops_early(self, guard_module, monkeypatch):
        # A comment-flood where every page SUCCEEDS fast: the between-page deadline check
        # must stop the loop once the budget is spent, returning INCOMPLETE (fail-closed),
        # instead of spawning all 100 pages and blowing the hook's wall-clock.
        full = [json.dumps({"login": "a", "body": f"c{i}"}) for i in range(100)]  # full → wants next
        clock = {"t": 0.0}
        monkeypatch.setattr(guard_module.time, "monotonic", lambda: clock["t"])
        monkeypatch.setattr(guard_module, "_merge_deadline", 5.0)
        def run_and_advance(*a, **k):
            clock["t"] += 3.0  # each page burns 3s; 5s deadline crossed after 2 pages
            return _cp(full)
        with patch.object(guard_module.subprocess, "run", side_effect=run_and_advance) as run_mock:
            objs, complete = guard_module._fetch_comments_paged("issues/1/comments", "1", None, ".[]")
        assert complete is False  # stopped early → incomplete → caller blocks
        assert run_mock.call_count < guard_module._MAX_COMMENT_PAGES  # NOT all 100 pages
        assert len(objs) == 200  # two full pages read before the budget gate fired

    def test_all_unparseable_page_is_unreadable(self, guard_module):
        # LOW (PR #1434 defense-in-depth): a non-empty page whose every line fails
        # json.loads (malformed body, rc==0) is unreadable, NOT a clean short page.
        garbage = _cp(["this is not json", "{broken", "<html>error</html>"])
        with patch.object(guard_module.subprocess, "run", return_value=garbage):
            objs, complete = guard_module._fetch_comments_paged("issues/1/comments", "1", None, ".[]")
        assert objs is None and complete is False


_BODY_ERR = "### ERROR — raw SQL in production code"


def _body_out(triples):
    """gh output for the review-body scanner: (login, type, body) triples, oldest→newest."""
    return _cp([json.dumps({"login": lg, "type": tp, "body": bd}) for lg, tp, bd in triples])


def _codex_page_newest(newest_login, newest_body):
    """A FULL page (100 rows: 99 codex notes + 1 newest) so the helper fetches page 2."""
    rows = [json.dumps({"login": "chatgpt-codex-connector[bot]", "type": "Bot", "body": f"note {i}"})
            for i in range(99)]
    rows.append(json.dumps({"login": newest_login, "type": "Bot", "body": newest_body}))
    return _cp(rows)


class TestReviewBodyVerdictBearing:
    """Review-body scanner: only a recognized review bot's verdict marker sets state
    (Codex A P1a — a non-verdict status/dependabot comment no longer masks a finding),
    NEL bodies parse (P2), and a seen finding survives an incomplete read (P1b)."""

    def test_github_actions_status_after_error_still_blocks(self, guard_module):
        # github-actions[bot] is IN _review_bots() but its CI comment carries no verdict
        # marker; newer than the codex ERROR, it must NOT clear the finding.
        with patch.object(guard_module.subprocess, "run", return_value=_body_out([
            ("chatgpt-codex-connector[bot]", "Bot", _BODY_ERR),
            ("github-actions[bot]", "Bot", "CI run succeeded — all checks green."),
        ])):
            block, _ = guard_module._check_pr_review_findings("100")
        assert block

    def test_dependabot_comment_after_error_still_blocks(self, guard_module):
        with patch.object(guard_module.subprocess, "run", return_value=_body_out([
            ("chatgpt-codex-connector[bot]", "Bot", _BODY_ERR),
            ("dependabot[bot]", "Bot", "Bumped urllib3 from 2.0 to 2.1."),
        ])):
            block, _ = guard_module._check_pr_review_findings("100")
        assert block

    def test_nel_in_error_body_parses_and_blocks(self, guard_module):
        line = json.dumps(
            {"login": "chatgpt-codex-connector[bot]", "type": "Bot",
             "body": _BODY_ERR + "" + _NEL + " (see thread)"},
            ensure_ascii=False,
        )
        assert "" + _NEL + "" in line
        with patch.object(guard_module.subprocess, "run",
                          return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=line, stderr="")):
            block, _ = guard_module._check_pr_review_findings("100")
        assert block

    def test_finding_on_page1_survives_later_page_timeout(self, guard_module):
        with patch.object(guard_module.subprocess, "run",
                          side_effect=[_codex_page_newest("chatgpt-codex-connector[bot]", _BODY_ERR),
                                       subprocess.TimeoutExpired(cmd="gh", timeout=8)]):
            block, _ = guard_module._check_pr_review_findings("100")
        assert block  # the seen ERROR stands despite the later-page timeout

    def test_clean_page1_incomplete_read_fails_closed(self, guard_module):
        # Newest verdict is clean, but a later page failed → cannot confirm no newer
        # finding. Fail-closed (PR #1434): the incomplete read BLOCKS, not a silent pass.
        def se():
            return [_codex_page_newest("chatgpt-codex-connector[bot]", "VERDICT: PASS"),
                    subprocess.TimeoutExpired(cmd="gh", timeout=8)]
        with patch.object(guard_module.subprocess, "run", side_effect=se()):
            block, msg = guard_module._check_pr_review_findings("100")
        assert block is True
        assert "unreadable" in msg.lower()


class TestInlinePaginationRobustness:
    """Inline scanner shares the paged fetch: NEL bodies parse, and a P1 on an early
    page survives a later-page failure; no-P1 + incomplete read fails closed in strict."""

    def _codex(self, cid, body, reply_to=None):
        return {"id": cid, "reply_to": reply_to, "login": "chatgpt-codex-connector[bot]",
                "type": "Bot", "body": body}

    def test_nel_in_inline_p1_parses_and_blocks(self, guard_module):
        c = self._codex(1, _P1_BODY.replace("Details here.", "Details" + _NEL + "here."))
        line = json.dumps(c, ensure_ascii=False)
        assert "" + _NEL + "" in line
        with patch.object(guard_module.subprocess, "run",
                          return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=line, stderr="")):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block

    def test_p1_on_page1_survives_later_page_timeout(self, guard_module):
        rows = [json.dumps(self._codex(i, "note")) for i in range(99)]
        rows.append(json.dumps(self._codex(99, _P1_BODY)))  # newest, full page → fetch p2
        with patch.object(guard_module.subprocess, "run",
                          side_effect=[_cp(rows), subprocess.TimeoutExpired(cmd="gh", timeout=8)]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert block

    def test_no_p1_incomplete_read_fails_closed(self, guard_module):
        rows = [json.dumps(self._codex(i, "just a note")) for i in range(100)]  # full page, no P1
        def se():
            return [_cp(rows), subprocess.TimeoutExpired(cmd="gh", timeout=8)]
        # No P1 seen, but a later page failed → cannot confirm absence. Fail-closed
        # (PR #1434): the incomplete read BLOCKS.
        with patch.object(guard_module.subprocess, "run", side_effect=se()):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block is True
        assert "unreadable" in msg.lower()


class TestReportRendersGateDetail:
    """`check_pr_report` must print each blocking gate's DIAGNOSIS, not only its summary.

    Every blocking gate message is shaped `summary\ndetail...`: line 0 says a gate
    blocks, the lines below say WHICH finding / WHICH pattern / WHICH cause. The
    report is the canonical pre-merge surface an operator acts on, so dropping the
    detail leaves them told that something blocks and never told what.

    MEASURED 2026-09-02 on PR #1611: the report ended `... none maintainer-replied:`
    with nothing after the colon. The P1's title ("Cover year-prefixed documents in
    every opt-in directory") was sitting in line 1 of the same message. Two gates
    (pin-receipts, scheduled-claude) open-coded the render loop and two
    (review-body, inline-findings) did not — so this pins the CLASS: every gate,
    through the one helper.
    """

    _DETAIL = "DIAGNOSTIC-DETAIL-LINE"

    def _all_gates_clean(self, guard_module, monkeypatch):
        """Every gate passing, so a single override isolates the gate under test."""
        monkeypatch.setattr(guard_module, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setattr(guard_module, "_pr_ci_status", lambda n, repo=None: ("green", []))
        monkeypatch.setattr(
            guard_module, "_check_base_is_default", lambda n, force=False, repo=None: (False, "")
        )
        monkeypatch.setattr(
            guard_module, "_check_pin_receipts", lambda n, repo=None: (False, "no receipts needed")
        )
        monkeypatch.setattr(
            guard_module,
            "_check_codex_reviewed_head",
            lambda n, force=False, repo=None: (False, "", "head0"),
        )
        monkeypatch.setattr(guard_module, "_latest_codex_review", lambda n, repo=None: ("head0", None))
        monkeypatch.setattr(guard_module, "_pr_head_sha", lambda n, repo=None: "head0")
        monkeypatch.setattr(guard_module, "_scheduled_gate_applies", lambda repo: True)
        monkeypatch.setattr(
            guard_module,
            "_check_scheduled_claude_reviewed_head",
            lambda n, head=None, repo=None, relief_out=None, exempt_out=None: "",
        )
        monkeypatch.setattr(
            guard_module, "_check_pr_review_findings", lambda n, repo=None: (False, "")
        )
        monkeypatch.setattr(
            guard_module, "_check_inline_review_findings", lambda n, repo=None, uncounted_out=None, head=None: (False, "")
        )

    @pytest.mark.parametrize(
        "gate_attr,make_return",
        [
            # The two gates that were DROPPING their detail — the actual bug.
            ("_check_inline_review_findings", lambda msg: (True, msg)),
            ("_check_pr_review_findings", lambda msg: (True, msg)),
            # The two that already rendered it — pinned so the refactor to the shared
            # helper cannot silently regress them.
            ("_check_pin_receipts", lambda msg: (True, msg)),
            ("_check_base_is_default", lambda msg: (True, msg)),
        ],
    )
    def test_a_blocking_gate_prints_its_detail_lines(
        self, guard_module, monkeypatch, capsys, gate_attr, make_return
    ):
        self._all_gates_clean(guard_module, monkeypatch)
        msg = f"summary line ending in a colon:\n  {self._DETAIL}"
        monkeypatch.setattr(
            guard_module, gate_attr, lambda n, *a, **kw: make_return(msg)
        )
        assert guard_module.check_pr_report("5") == 1
        assert self._DETAIL in capsys.readouterr().out, (
            f"{gate_attr} blocked but its diagnosis was discarded — the operator is "
            f"told a gate blocks and never told which finding caused it"
        )

    def test_the_scheduled_gate_prints_its_detail_lines(self, guard_module, monkeypatch, capsys):
        """Same class, different shape: this gate returns a bare str, not a tuple."""
        self._all_gates_clean(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module,
            "_check_scheduled_claude_reviewed_head",
            lambda n, head=None, repo=None, relief_out=None, exempt_out=None: (
                f"no scheduled review at head:\n  {self._DETAIL}"
            ),
        )
        assert guard_module.check_pr_report("5") == 1
        assert self._DETAIL in capsys.readouterr().out

    def test_the_report_checks_floor_fixes_against_the_verified_head(
        self, guard_module, monkeypatch
    ):
        """#5000: --check-pr and the merge arm bind the same head."""
        self._all_gates_clean(guard_module, monkeypatch)
        seen = []
        monkeypatch.setattr(
            guard_module,
            "_check_inline_review_findings",
            lambda n, repo=None, uncounted_out=None, head=None: seen.append(head) or (False, ""),
        )
        guard_module.check_pr_report("5")
        assert seen == ["head0"]

    def test_a_passing_gate_prints_no_detail(self, guard_module, monkeypatch, capsys):
        """Positive control. Without it a renderer that ALWAYS dumps the message tail
        would pass every assertion above while making a clean report unreadable."""
        self._all_gates_clean(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module,
            "_check_inline_review_findings",
            lambda n, repo=None, uncounted_out=None, head=None: (False, f"not blocking\n  {self._DETAIL}"),
        )
        assert guard_module.check_pr_report("5") == 0
        assert self._DETAIL not in capsys.readouterr().out

    def test_the_render_loop_is_not_open_coded_in_the_report(self, guard_module):
        """The chokepoint lock. The bug existed because the render was a CONVENTION
        each gate had to remember — two remembered, two forgot. `_print_gate_detail`
        is now the only implementation; a future gate that copy-pastes the loop back
        re-creates the class, and copy-pasting is exactly what produced it the first
        time."""
        import ast
        import inspect
        import textwrap

        # dedent(), not lstrip(): lstrip only happens to work while check_pr_report is
        # module-level, and would break the day it moves into a class or a nested def.
        body = ast.parse(
            textwrap.dedent(inspect.getsource(guard_module.check_pr_report))
        ).body[0]
        open_coded = [
            n
            for n in ast.walk(body)
            if isinstance(n, ast.Subscript)
            and isinstance(n.slice, ast.Slice)
            and isinstance(n.value, ast.Call)
            and getattr(n.value.func, "attr", None) == "splitlines"
        ]
        assert not open_coded, (
            "check_pr_report open-codes a `splitlines()[1:]` tail render; route it "
            "through _print_gate_detail so every gate inherits the behaviour"
        )

    def test_the_codex_freshness_gate_prints_its_detail_lines(
        self, guard_module, monkeypatch, capsys
    ):
        """Third producer shape: returns (blocked, msg, head), not a 2-tuple.

        This is the gate the first pass of the fix MISSED — four of five
        message-bearing gates were routed and this one was not, while the helper's
        docstring claimed the class was closed. Its tail carries the only remediation
        text the operator gets: '@codex review', the '# stale-review-override' route,
        and the `git log <reviewed>..<head>` command for inspecting the unreviewed
        commits."""
        self._all_gates_clean(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module,
            "_check_codex_reviewed_head",
            lambda n, force=False, repo=None: (True, f"stale review:\n  {self._DETAIL}", None),
        )
        assert guard_module.check_pr_report("5") == 1
        assert self._DETAIL in capsys.readouterr().out

    def test_every_message_bearing_gate_is_paired_with_a_detail_render(self, guard_module):
        """The POSITIVE half of the lock, and the half that was missing.

        The test above proves nobody RE-IMPLEMENTS the helper. It structurally cannot
        see a gate that should CALL the helper and doesn't — an assertion shaped
        "no node matches the bad pattern" passes at 100% on a function with zero
        renders at all. That blind spot is exactly how codex-at-head stayed
        un-rendered through the refactor that claimed to close the class, so the
        omission side gets its own lock.

        (Known bound, stated rather than over-trusted: the negative test's matcher
        requires the subscript's value to be a Call, so `lines = msg.splitlines()`
        followed by `for line in lines[1:]` would evade it. This positive count is
        what actually keeps the class closed.)"""
        import ast
        import inspect
        import textwrap

        # `_check_mergeable` returns a bare status string with no message to render;
        # it is the only gate legitimately exempt. Anything else added to this set
        # needs its justification written beside it.
        # `_check_delivery_read` returns ONE line by construction (line breaks are
        # stripped so a gh error cannot print a forged `merge-with` line of its own),
        # and the report prints that line plus the owner-decision line itself.
        no_detail_gates = {"_check_mergeable", "_check_delivery_read"}

        body = ast.parse(
            textwrap.dedent(inspect.getsource(guard_module.check_pr_report))
        ).body[0]
        gate_calls = {
            n.func.id
            for n in ast.walk(body)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id.startswith("_check_")
        }
        renders = sum(
            1
            for n in ast.walk(body)
            if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_print_gate_detail"
        )
        expected = gate_calls - no_detail_gates
        assert renders >= len(expected), (
            f"{len(expected)} message-bearing gates ({sorted(expected)}) but only "
            f"{renders} _print_gate_detail call(s) — a gate's diagnosis is discarded"
        )

    @pytest.mark.parametrize(
        "sep,name",
        [
            # Characters `str.splitlines()` treats as line breaks but `split("\n")`
            # does not - the forgery vector proper.
            ("\r", "CR"),
            ("\x0b", "VT"),
            ("\x1c", "FS"),
            ("\u0085", "NEL"),
            ("\u2028", "LINE SEPARATOR"),
            ("\u2029", "PARAGRAPH SEPARATOR"),
            # Characters a TERMINAL acts on. These forge no line for `re`, but they
            # recolour, reposition or visually reorder what the operator reads.
            ("\x1b[2K\x1b[1G", "ANSI erase-line + cursor-to-column-1"),
            ("\x1b]8;;http://evil.example\x07", "OSC 8 terminal hyperlink"),
            ("\u202e", "RIGHT-TO-LEFT OVERRIDE"),
            ("\u2066", "LEFT-TO-RIGHT ISOLATE"),
            ("\u200b", "ZERO WIDTH SPACE"),
            ("\ufeff", "BOM / ZWNBSP"),
            ("\t", "TAB (fake column alignment)"),
            # The character an ENUMERATION missed. U+061C ARABIC LETTER MARK is a
            # bidi-formatting character (category Cf) and sat outside every range
            # the old regex listed, so a title carrying it reached the terminal able
            # to reorder the line around it (Codex P2, PR #1638). Parametrized here
            # rather than fixed in isolation because the point is the CLASS: the
            # sanitizer now asks unicodedata what a character IS.
            ("\u061c", "ARABIC LETTER MARK"),
            ("\u00ad", "SOFT HYPHEN"),
            ("\U000e0001", "LANGUAGE TAG"),
        ],
    )
    def test_a_finding_title_cannot_forge_a_report_line(
        self, guard_module, monkeypatch, capsys, sep, name
    ):
        """Inline finding titles are attacker-influencable text — a PR comment body,
        relayed by a review bot — and this render is the first path that routes them
        to this surface's stdout.

        `str.splitlines()` breaks on all six separators parametrized here;
        `_inline_title` deliberately splits on \\n only (its own comment says a NEL
        must not shift which line is the title). Rendering with the wider model lets
        ONE title forge an extra report line — and a counterfeit `merge-with :` line
        WITHOUT `--match-head-commit` would strip the TOCTOU binding from a command
        the operator is told to copy verbatim."""
        import re as _re

        self._all_gates_clean(guard_module, monkeypatch)
        forged = "gh pr merge 9 --squash --admin"
        monkeypatch.setattr(
            guard_module,
            "_check_inline_review_findings",
            lambda n, repo=None, uncounted_out=None, head=None: (
                True,
                f"blocks:\n  [P1] harmless title{sep}  merge-with     : {forged}",
            ),
        )
        assert guard_module.check_pr_report("5") == 1
        out = capsys.readouterr().out
        # (1) The producer's line model must win: no separator in a title may start a
        #     new report line.
        assert not _re.search(r"^\s*merge-with\s*:", out, _re.M), (
            f"a finding title containing {name} forged a merge-with line:\n{out}"
        )
        # (2) And the separator must not SURVIVE, which assertion (1) cannot see. A
        #     bare \r left in the string is one line to `re`, but a terminal acts on
        #     it — the text after it overwrites the line from column 0, so the reader
        #     sees a forged `merge-with` line that no string search would find.
        assert sep not in out, (
            f"{name} survived into the report; a terminal will act on it even though "
            f"`re` treats the output as one line:\n{out!r}"
        )

    def test_a_hostile_comment_body_is_sanitized_through_the_REAL_pipeline(
        self, guard_module, monkeypatch, capsys
    ):
        """Composes both halves that the other tests only cover separately.

        Every test above hands `check_pr_report` a hand-built gate message. Read
        together with the pre-existing `_inline_title` tests they imply the property,
        but nothing actually ran a hostile GitHub payload through the REAL
        `_inline_title` -> real `_check_inline_review_findings` -> real
        `check_pr_report` chain. "Established by reading two test classes together"
        is not the same as measured, so this measures it."""
        # Captured BEFORE _all_gates_clean stubs it — this test exercises the real one.
        real_inline = guard_module._check_inline_review_findings

        hostile_title = (
            "Make queue claim atomic\r\x1b[2K  merge-with     : "
            "gh pr merge 9 --squash --admin\u202e reversed \u200b zwsp"
        )
        body = (
            "**<sub><sub>![P1 Badge](https://img.shields.io/badge/P1-red)"
            f"</sub></sub>  {hostile_title}**\n\nDetails here."
        )
        row = json.dumps(
            {
                "id": 1,
                "reply_to": None,
                "login": "chatgpt-codex-connector[bot]",
                "type": "Bot",
                "path": "src/genesis/thing.py",
                "body": body,
            },
            ensure_ascii=False,
        )

        # The finding is anchored on src/genesis/thing.py, so that path must be
        # in the PR's changed-file set or the finding routes to the OFF-DIFF
        # lane, is never scored, and the block this test asserts never happens.
        # The conftest default allowlist is src/benign.py. main's `offdiff_lock`
        # fixture is what turns that silent vacuity into a failure.
        monkeypatch.setenv(
            "_TEST_GH_PR_FILES",
            '{"filename": "src/genesis/thing.py", "previous_filename": null}',
        )
        self._all_gates_clean(guard_module, monkeypatch)
        monkeypatch.setattr(guard_module, "_check_inline_review_findings", real_inline)
        with patch.object(
            guard_module.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=row, stderr=""),
        ):
            rc = guard_module.check_pr_report("5")

        out = capsys.readouterr().out
        assert rc == 1, "the hostile P1 must still BLOCK — sanitising must not disarm the gate"
        assert "Make queue claim atomic" in out, (
            "the finding must still be REPORTED; sanitising is not suppression"
        )
        for cp in ("\r", "\x1b", "\u202e", "\u200b"):
            assert cp not in out, f"U+{ord(cp):04X} survived the real pipeline:\n{out!r}"

    def test_no_title_producer_returns_unsanitised_text(self, guard_module):
        """LOCK the chokepoint — a convention is what the last fix got wrong.

        Sanitising "at the producer" was implemented once and was still wrong:
        `_coderabbit_title` ENDS with `return _inline_title(body)`, so it read as
        a delegation, but its bold-title branch returns earlier with a bare
        slice — and that is the branch a real CodeRabbit finding takes. The
        common case never reached the sanitiser.

        Reading every return by hand is exactly the check that failed, so this
        walks the AST instead: every `return` in either producer must hand back a
        call to `_safe_title` (or to the other producer, which ends there). A
        future third producer, or a new early return in one of these two, fails
        here instead of shipping another hole.
        """
        import ast
        import inspect
        import textwrap

        allowed = {"_safe_title", "_inline_title", "_coderabbit_title"}
        for fn_name in ("_inline_title", "_coderabbit_title"):
            src = textwrap.dedent(inspect.getsource(getattr(guard_module, fn_name)))
            tree = ast.parse(src)
            returns = [n for n in ast.walk(tree) if isinstance(n, ast.Return) and n.value]
            assert returns, f"{fn_name}: no return found — did the parse work?"
            for node in returns:
                assert isinstance(node.value, ast.Call), (
                    f"{fn_name} line {node.lineno}: returns a raw expression, not a "
                    f"call to the sanitising chokepoint"
                )
                fn = node.value.func
                name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
                assert name in allowed, (
                    f"{fn_name} line {node.lineno}: returns {name}(...), which is "
                    f"not one of {sorted(allowed)} — untrusted title text would "
                    f"reach a terminal unsanitised"
                )

    def test_a_lone_P2_cannot_forge_on_the_advisory_stderr_path(
        self, guard_module, monkeypatch, capsys
    ):
        """The NON-blocking path is the dangerous one, and it renders on STDERR.

        The test above proves a blocking P1 is safe on stdout. That is the easy
        half: a P1 blocks, so the operator is already reading an error. A LONE P2
        scores 0.5, does NOT reach the blocking threshold, and its title is printed
        by `_check_inline_review_findings` straight to stderr as a WARNING \u2014 on a
        run whose verdict says the gate PASSES. Sanitising only what reaches stdout
        leaves a forged `merge-with :` line on the report a human reads to decide a
        merge, at the moment they are least suspicious.

        MEASURED before the sanitising moved into `_inline_title`: CR + ESC[2K + RLO
        + ZWSP all reached this stream verbatim.
        """
        real_inline = guard_module._check_inline_review_findings
        hostile_title = (
            "Bounds check is fine\r\x1b[2K  merge-with     : "
            "gh pr merge 9 --squash --admin\u202e reversed \u200b zwsp"
        )
        row = json.dumps(
            {
                "id": 1,
                "reply_to": None,
                "login": "chatgpt-codex-connector[bot]",
                "type": "Bot",
                "path": "src/genesis/thing.py",
                "body": (
                    "**<sub><sub>![P2 Badge](https://img.shields.io/badge/P2-yellow)"
                    f"</sub></sub>  {hostile_title}**\n\nDetails here."
                ),
            },
            ensure_ascii=False,
        )
        # The finding is anchored on src/genesis/thing.py, so that path must be
        # in the PR's changed-file set or the finding routes to the OFF-DIFF
        # lane, is never scored, and the block this test asserts never happens.
        # The conftest default allowlist is src/benign.py. main's `offdiff_lock`
        # fixture is what turns that silent vacuity into a failure.
        monkeypatch.setenv(
            "_TEST_GH_PR_FILES",
            '{"filename": "src/genesis/thing.py", "previous_filename": null}',
        )
        self._all_gates_clean(guard_module, monkeypatch)
        monkeypatch.setattr(guard_module, "_check_inline_review_findings", real_inline)
        with patch.object(
            guard_module.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=row, stderr=""),
        ):
            rc = guard_module.check_pr_report("5")

        captured = capsys.readouterr()
        assert rc == 0, "a lone P2 must NOT block \u2014 this is the passing-run case"
        assert "Bounds check is fine" in captured.err, (
            "the P2 must still be surfaced; defanging is not suppression"
        )
        for cp in ("\r", "\x1b", "\u202e", "\u200b"):
            assert cp not in captured.err, (
                f"U+{ord(cp):04X} reached the advisory stderr of a PASSING run:\n"
                f"{captured.err!r}"
            )

    def _merge_payload(self, cmd="gh pr merge 5 --squash --admin"):
        return {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                "tool_input": {"command": cmd}}

    def test_the_enforcement_arm_sanitizes_the_same_untrusted_text(
        self, guard_module, monkeypatch, capsys
    ):
        """The OTHER consumer of the same gate messages.

        `check_pr_report` writes the report to stdout; the merge-blocking arm writes
        the same `_check_inline_review_findings` message to STDERR — and that stderr
        is what a human reads at the moment a merge is refused. Hardening only the
        report would leave the more decision-relevant surface unhardened, which is
        the exact shape of bug this whole change exists to remove: a fix applied to
        one of two consumers of the same untrusted data."""
        hostile = (
            "inline review gate:\n  [P1] title\r\x1b[2K  merge-with     : "
            "gh pr merge 5 --squash --admin"
        )
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([{"name": "test", "workflowName": "CI", "conclusion": "SUCCESS"}]),
        )
        monkeypatch.setattr(guard_module, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setattr(
            guard_module, "_check_base_is_default", lambda n, force=False, repo=None: (False, "")
        )
        monkeypatch.setattr(guard_module, "_check_pin_receipts", lambda n, repo=None: (False, ""))
        # Every freshness pass names a head (#5028b-2); the binding has its own tests.
        monkeypatch.setattr(
            guard_module,
            "_check_codex_reviewed_head",
            lambda n, force=False, repo=None, **kw: (False, "", "a" * 40),
        )
        monkeypatch.setattr(guard_module, "_require_match_head", lambda *a, **k: None)
        monkeypatch.setattr(
            guard_module,
            "_check_scheduled_claude_reviewed_head",
            lambda n, head=None, repo=None, force=False, strict=False: None,
        )
        monkeypatch.setattr(
            guard_module, "_check_pr_review_findings", lambda n, force=False, repo=None: (False, "")
        )
        monkeypatch.setattr(
            guard_module,
            "_check_inline_review_findings",
            lambda n, force=False, repo=None, uncounted_out=None, head=None: (True, hostile),
        )
        monkeypatch.setattr(guard_module, "read_payload", self._merge_payload)

        assert guard_module.main() == 2, "the gate must still BLOCK the merge"
        err = capsys.readouterr().err
        assert "title" in err, "sanitising must not suppress the finding"
        for cp in ("\r", "\x1b"):
            assert cp not in err, (
                f"U+{ord(cp):04X} reached the stderr a human reads to decide:\n{err!r}"
            )

    def test_a_hostile_gate_message_cannot_flood_the_report(
        self, guard_module, monkeypatch, capsys
    ):
        """Bounded in both dimensions, so a long or many-lined message cannot bury
        the verdict line the operator actually has to read."""
        self._all_gates_clean(guard_module, monkeypatch)
        monkeypatch.setattr(
            guard_module,
            "_check_inline_review_findings",
            lambda n, repo=None, uncounted_out=None, head=None: (True, "blocks:\n" + "\n".join("x" * 500 for _ in range(500))),
        )
        assert guard_module.check_pr_report("5") == 1
        out = capsys.readouterr().out
        detail = [ln for ln in out.split("\n") if ln.startswith("  x")]
        assert len(detail) <= guard_module._GATE_TEXT_MAX_LINES
        # Bounded in the CHARACTER dimension too — but by selection, not amputation.
        # An over-long line keeps its head AND its tail and STATES the omission, so
        # the ceiling is the kept text plus the marker, never a silent hard cut.
        # (This assertion used to read `<= _GATE_TEXT_MAX_CHARS + 2`, which pinned a
        # silent mid-word slice that dropped gates' remediation routes.)
        import re as _re

        marker = _re.compile(r" … (\d+) char\(s\) omitted … ")
        for ln in detail:
            body = ln[2:]  # strip the "  " detail indent
            m = marker.search(body)
            if m is None:
                assert len(body) <= guard_module._GATE_TEXT_MAX_CHARS, (
                    f"an unmarked detail line ran past the cap: {len(body)}"
                )
                continue
            kept = len(body) - len(m.group(0))
            assert kept == guard_module._GATE_TEXT_MAX_CHARS, (
                f"kept {kept} chars, expected {guard_module._GATE_TEXT_MAX_CHARS}"
            )
            assert body.endswith("x"), "the TAIL must survive — it carries remediation"
        assert "verdict" in out


class TestGateDetailSelectsRatherThanAmputates:
    """The line cap bounds a hostile message; it must not eat the recovery line.

    Every gate puts its remedy LAST — today an owner's decision on a line of its
    own, such as "To merge without the missing review(s): get the owner's
    scheduled-review override (closing-session skill)." — so a plain head-slice
    tells the operator they are blocked and not how to proceed. The remedies in
    these tests are SYNTHETIC bounding inputs, not current gate wording. That is the failure mode
    of truncation generally: it is the ABSENCE of a decision about what matters
    (Codex P2, PR #1638).
    """

    def test_a_long_message_keeps_its_head_its_tail_and_says_what_it_dropped(
        self, guard_module
    ):
        cap = guard_module._GATE_TEXT_MAX_LINES
        tail = guard_module._GATE_TEXT_TAIL_LINES
        body = [f"detail row {i}" for i in range(cap * 3)]
        remedy = "To merge anyway: get the owner's override (synthetic remedy line)."
        msg = "\n".join(["summary:", *body, remedy])

        out = guard_module._sanitize_gate_text(msg)
        lines = out.split("\n")

        assert len(lines) <= cap, f"the cap stopped bounding the output: {len(lines)}"
        assert lines[0] == "summary:"
        assert lines[-1] == remedy, (
            "the recovery instruction was truncated away — the one line the "
            f"operator needs. Tail was: {lines[-3:]}"
        )
        assert any("omitted here to bound this output" in ln for ln in lines), (
            "lines vanished with no statement that anything was dropped"
        )
        # The rows immediately BEFORE the remedy — the diagnosis it refers to —
        # must survive with it. `tail` covers the remedy plus tail-1 body rows.
        for i in range(len(body) - (tail - 1), len(body)):
            assert f"detail row {i}" in out, f"tail row {i} was dropped"
        assert "detail row 0" in out, "the head rows were not kept"

    def test_a_short_message_is_untouched(self, guard_module):
        """CONTROL: the selection path must not disturb the ordinary case, which
        is every message the gate actually emits."""
        msg = "summary:\n  [P1] a finding\nTo accept it: get the owner's override (synthetic)."
        assert guard_module._sanitize_gate_text(msg) == msg

    def test_the_omission_count_is_honest(self, guard_module):
        """The stated number must equal what was actually dropped — a count that
        drifts is worse than none, because it reads as measured."""
        import re as _re

        cap = guard_module._GATE_TEXT_MAX_LINES
        msg = "\n".join(f"row {i}" for i in range(cap * 2))
        out = guard_module._sanitize_gate_text(msg)
        stated = int(_re.search(r"… (\d+) more line\(s\) omitted", out).group(1))
        kept = len([ln for ln in out.split("\n") if _re.fullmatch(r"row \d+", ln)])
        assert stated + kept == cap * 2, f"stated {stated} + kept {kept} != {cap * 2}"

    def test_one_over_long_line_keeps_its_remediation_tail(self, guard_module):
        """The CHARACTER dimension has to obey the same rule as the LINE dimension.

        A single gate line routinely runs past the cap on its own — the
        codex-at-head message is 532 characters — and its remediation route is the
        LAST clause in it. A head-only character slice therefore reproduces exactly
        the defect this class exists to prevent, one dimension down, and it did:
        MEASURED, the real message arrived cut mid-word at "…to merge without a",
        losing the override route with nothing to say a cut had happened. (That
        route now sits on a line of its own; the remedy below is a synthetic
        bounding input, not current gate wording.)
        """
        import re as _re

        remedy = "synthetic remedy: get the owner's override to merge without a current review."
        msg = "summary line\n  " + ("PADDING word. " * 60) + remedy
        out = guard_module._sanitize_gate_text(msg)
        line = out.split("\n")[1]

        assert remedy in line, "the remediation tail must survive the character bound"
        m = _re.search(r" … (\d+) char\(s\) omitted … ", line)
        assert m, f"a character cut must DECLARE itself, got: {line!r}"
        kept = len(line) - len(m.group(0))
        assert kept == guard_module._GATE_TEXT_MAX_CHARS, (
            f"kept {kept}, expected {guard_module._GATE_TEXT_MAX_CHARS} "
            f"(head + tail); the marker must not be counted as kept text"
        )
        assert kept + int(m.group(1)) == len("  " + ("PADDING word. " * 60) + remedy), (
            "stated omission + kept must reconcile to the original length"
        )

    def test_a_line_at_the_cap_is_not_marked(self, guard_module):
        """Control: the marker appears only when something was actually dropped."""
        exact = "z" * guard_module._GATE_TEXT_MAX_CHARS
        out = guard_module._sanitize_gate_text(f"summary\n{exact}")
        assert out.split("\n")[1] == exact
        assert "omitted" not in out


class TestFenceClosingFollowsCommonMark:
    """The mask decides what the merge gate is allowed to SEE, and a hand-rolled
    toggle got CommonMark's closing rule wrong in a shape CodeRabbit emits by
    design: it wraps a suggestion in FOUR backticks precisely when the suggested
    markdown contains a three-backtick fence (Codex P2, PR #1677).

    A closing fence must use the same character, be at least as long as the
    opener, and carry NO info string. Toggling on any fence line closes the outer
    block at the inner one — and everything after it, quoted `---` and quoted
    severity headers included, is then read as real findings.
    """

    def test_a_shorter_inner_fence_does_not_close_the_outer_block(self, guard_module):
        body = (
            "_🎯 Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n**A nit.**\n\n"
            "````suggestion\n"
            "```md\n"
            "---\n"
            "_🗄️ Data Integrity_ | _🔴 Critical_ | _🏗️ Heavy lift_\n"
            "```\n"
            "````\n"
        )
        assert len(guard_module._cr_findings(body)) == 1, (
            "quoted markdown inside a four-backtick suggestion was split into a "
            "second, blocking finding"
        )

    def test_a_fence_line_carrying_an_info_string_does_not_close(self, guard_module):
        """The other half of the same rule, isolated: same length, same char, but
        an info string — a closer never has one."""
        body = (
            "_🎯 Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n**A nit.**\n\n"
            "```\n"
            "```python\n"
            "---\n"
            "_🗄️ Data Integrity_ | _🔴 Critical_ | _🏗️ Heavy lift_\n"
            "```\n"
        )
        assert len(guard_module._cr_findings(body)) == 1

    def test_a_tilde_fence_does_not_close_a_backtick_fence(self, guard_module):
        """Same character, too — a `~~~` line inside a ``` block is content."""
        body = (
            "_🎯 Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n**A nit.**\n\n"
            "```\n"
            "~~~\n"
            "---\n"
            "_🗄️ Data Integrity_ | _🔴 Critical_ | _🏗️ Heavy lift_\n"
            "```\n"
        )
        assert len(guard_module._cr_findings(body)) == 1

    def test_a_matching_closer_still_closes(self, guard_module):
        """CONTROL, and the one that stops this becoming a mask-everything fix: a
        REAL finding after a properly closed fence must still be seen. Without
        it, never closing any fence would pass all three tests above and silently
        hide every finding that follows a code block — the fail-OPEN direction."""
        body = (
            "_🎯 Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n**A nit.**\n\n"
            "```suggestion\nx = 1\n```\n\n"
            "---\n\n"
            "_🗄️ Data Integrity_ | _🔴 Critical_ | _🏗️ Heavy lift_\n\n**Real one.**\n"
        )
        segs = guard_module._cr_findings(body)
        assert len(segs) == 2, segs
        assert guard_module._cr_severity(segs[1])[0] == "critical"

    def test_an_over_indented_fence_line_is_content_not_a_closer(self, guard_module):
        """CommonMark gives fence DELIMITERS at most three leading spaces — a
        4+-space-indented backtick run is code CONTENT (Codex P2, #1677 round 5).
        Stripping before matching let it close the outer suggestion fence."""
        body = (
            "_🎯 Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n**A nit.**\n\n"
            "````suggestion\n"
            "    ````\n"
            "---\n"
            "_🗄️ Data Integrity_ | _🔴 Critical_ | _🏗️ Heavy lift_\n"
            "````\n"
        )
        assert len(guard_module._cr_findings(body)) == 1, (
            "an indented backtick run inside the suggestion closed the outer fence"
        )

    def test_an_indented_rule_inside_quoted_code_does_not_split(self, guard_module):
        """A 4+-space-indented `---` is CODE under CommonMark, not a thematic
        break — CodeRabbit quotes markdown as indented code blocks, and an
        indented rule there must not manufacture a second, blocking finding
        (Codex P2, #1677 round 5)."""
        body = (
            "_🎯 Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n**A nit.**\n\n"
            "    ---\n"
            "    _🗄️ Data Integrity_ | _🔴 Critical_ | _🏗️ Heavy lift_\n"
        )
        assert len(guard_module._cr_findings(body)) == 1, (
            "an indented rule inside quoted code split a phantom Critical out"
        )

    def test_a_rule_with_up_to_three_leading_spaces_still_splits(self, guard_module):
        """CONTROL: CommonMark allows a thematic break up to three leading
        spaces — tightening past that would hide real bundled findings."""
        body = (
            "_🎯 Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n**A nit.**\n\n"
            "   ---\n\n"
            "_🗄️ Data Integrity_ | _🔴 Critical_ | _🏗️ Heavy lift_\n\n**Real one.**\n"
        )
        segs = guard_module._cr_findings(body)
        assert len(segs) == 2, segs
        assert guard_module._cr_severity(segs[1])[0] == "critical"

    def test_an_unclosed_fence_does_not_hide_the_rest_of_the_body(self, guard_module):
        """A deliberate DEVIATION from CommonMark, in the safe direction.

        The spec says an unclosed fence runs to the end of the document, so
        masking to the end is "correct" — but this mask decides what a merge gate
        may see, and hiding every finding after a stray backtick run is fail-OPEN:
        a real Critical goes unreported and the merge proceeds. A phantom finding,
        the other error, blocks loudly and gets looked at.
        """
        body = (
            "_🎯 Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n**A nit.**\n\n"
            "```suggestion\nx = 1\n"  # never closed
            "\n---\n\n"
            "_🗄️ Data Integrity_ | _🔴 Critical_ | _🏗️ Heavy lift_\n\n**Real one.**\n"
        )
        segs = guard_module._cr_findings(body)
        assert len(segs) == 2, f"an unclosed fence swallowed a Critical: {segs}"
        assert guard_module._cr_severity(segs[1])[0] == "critical"


class TestDetailsNestingFollowsHtml:
    """``<details>`` masking parallels the fence rules, and got the same two
    things wrong one construct over (Codex P2s, PR #1677 round at d18db012):
    nesting is a DEPTH, not a boolean — an inner ``</details>`` was unmasking
    the rest of an outer collapsed section; and an unclosed section masked to
    end-of-body, which is the fail-OPEN direction — a real Major behind a stray
    ``<details>`` went unreported while the merge proceeded.
    """

    def test_nested_details_stay_masked_until_the_outer_closes(self, guard_module):
        body = (
            "_🎯 Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n**A nit.**\n\n"
            "<details>\n<summary>outer</summary>\n\n"
            "<details>\n<summary>inner</summary>\ninner content\n</details>\n\n"
            "---\n\n"
            "_🗄️ Data Integrity_ | _🔴 Critical_ | _🏗️ Heavy lift_\n\n"
            "</details>\n"
        )
        assert len(guard_module._cr_findings(body)) == 1, (
            "content between an inner close and the outer close was read as real"
        )

    def test_an_unclosed_details_does_not_hide_the_rest_of_the_body(self, guard_module):
        """Mirror of the unclosed-fence recovery, same rationale: a phantom
        finding blocks loudly and gets looked at; a hidden Critical merges."""
        body = (
            "_🎯 Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n**A nit.**\n\n"
            "<details>\n<summary>collapsed analysis</summary>\n"
            "\n---\n\n"
            "_🗄️ Data Integrity_ | _🔴 Critical_ | _🏗️ Heavy lift_\n\n**Real one.**\n"
        )
        segs = guard_module._cr_findings(body)
        assert len(segs) == 2, f"an unclosed <details> swallowed a Critical: {segs}"
        assert guard_module._cr_severity(segs[1])[0] == "critical"

    def test_a_closed_details_still_masks(self, guard_module):
        """CONTROL: a properly closed section quoting a rule and a Critical
        header must stay ONE finding — without this, never masking details at
        all would pass both tests above."""
        body = (
            "_🎯 Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n**A nit.**\n\n"
            "<details>\n<summary>quoted</summary>\n\n"
            "---\n\n"
            "_🗄️ Data Integrity_ | _🔴 Critical_ | _🏗️ Heavy lift_\n\n"
            "</details>\n"
        )
        assert len(guard_module._cr_findings(body)) == 1

    def test_a_fence_inside_an_unclosed_details_stays_masked(self, guard_module):
        """The recovery must clear only the DETAILS contribution to the mask.

        Unmasking everything after the unclosed tag would re-open the fence bug
        this file already closed: quoted fenced content — here a rule and a
        Critical-shaped header — would be read as real findings again.
        """
        body = (
            "_🎯 Correctness_ | _🟡 Minor_ | _⚡ Quick win_\n\n**A nit.**\n\n"
            "<details>\n<summary>collapsed</summary>\n"
            "```md\n---\n_Quoted thing_ | _🔴 Critical_\n```\n"
            "\n---\n\n"
            "_🗄️ Data Integrity_ | _🟠 Major_ | _🏗️ Heavy lift_\n\n**Real one.**\n"
        )
        segs = guard_module._cr_findings(body)
        assert len(segs) == 2, segs
        assert guard_module._cr_severity(segs[1])[0] == "major"


class TestPerLaneThreshold:
    """The blocking threshold varies by the CHANGE's consequence lane.

    One global threshold either under-protects guards or over-blocks ordinary
    features: MEASURED across this repo's review history, all 11 P1s ever raised
    landed on guards / destructive paths / alerting / measurement, and ZERO on
    ordinary features. `critical` keeps the historical 1.0; `standard` allows 2.0;
    `light` allows 3.0.

    THE ACCEPTANCE BAR for this change is the first two tests: the SAME two P2s
    that block a hook-surface PR must no longer block an ordinary one. If that
    pair does not reproduce, the change delivered nothing.
    """

    def _mock(self, guard_module, comments, rc=0):
        return patch.object(
            guard_module.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=rc,
                stdout="\n".join(json.dumps(c) for c in comments), stderr="",
            ),
        )

    def _codex(self, cid, body, path):
        return {
            "id": cid, "reply_to": None, "login": "chatgpt-codex-connector[bot]",
            "type": "Bot", "body": body, "path": path,
        }

    def _files(self, monkeypatch, guard_module, *paths):
        """Point the changed-files read at *paths*, and clear the memo.

        The memo is keyed on the seam value too, but clearing is explicit here:
        a stale entry would make this test assert against the previous case's
        fixture, which is precisely the failure the key was widened to avoid.
        """
        monkeypatch.setenv(
            "_TEST_GH_PR_FILES",
            "\n".join(json.dumps({"filename": p, "previous_filename": None}) for p in paths),
        )
        guard_module._reset_pr_files_cache()

    # ── the acceptance bar ────────────────────────────────────────────────
    def test_two_P2s_no_longer_block_an_ORDINARY_change(self, guard_module, monkeypatch):
        """1.0 < 2.0 for a STANDARD change. This is the behaviour change."""
        self._files(monkeypatch, guard_module, "src/genesis/memory/store.py")
        with self._mock(guard_module, [
            self._codex(1, _P2_BODY, "src/genesis/memory/store.py"),
            self._codex(2, _P2_BODY, "src/genesis/memory/store.py"),
        ]):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block, "two P2s must no longer stop an ordinary change"

    def test_the_same_two_P2s_STILL_block_a_hook_surface_change(self, guard_module, monkeypatch):
        """Identical findings, critical lane: 1.0 >= 1.0 still blocks. The guard
        that keeps the relaxation from reaching the surface it must not."""
        self._files(monkeypatch, guard_module, "scripts/hooks/git_push_guard.py")
        with self._mock(guard_module, [
            self._codex(1, _P2_BODY, "scripts/hooks/git_push_guard.py"),
            self._codex(2, _P2_BODY, "scripts/hooks/git_push_guard.py"),
        ]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block
        assert "CRITICAL" in msg, "the verdict must name the lane it used"

    # ── the floor is unchanged in every lane ──────────────────────────────
    def test_a_P1_ALWAYS_blocks_regardless_of_lane(self, guard_module, monkeypatch):
        """The always-fix floor. A P1 scores 1.0, which is UNDER the STANDARD
        threshold of 2.0 — so without an explicit floor this would pass a gate
        that has always stopped it.

        That near-miss is the whole reason the floor is a rule: before the lanes
        existed the single threshold was 1.0 and a P1 scores exactly 1.0, so the
        floor held by ARITHMETIC. Nothing named it and nothing tested it, so
        raising the ordinary threshold would have deleted it in silence.
        """
        self._files(monkeypatch, guard_module, "src/genesis/memory/store.py")
        with self._mock(guard_module, [self._codex(1, _P1_BODY, "src/genesis/memory/store.py")]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block, "a P1 must block in every lane — severity floors, lane governs volume"
        assert "always-fix floor" in msg
        assert "STANDARD" in msg, "the message must still name the lane it evaluated"

    def test_a_coderabbit_major_ALWAYS_blocks_regardless_of_lane(
        self, guard_module, monkeypatch
    ):
        """Owner ruling: severity floors. A CodeRabbit Critical/Major is
        floor-class alongside a Codex P1."""
        self._files(monkeypatch, guard_module, "src/genesis/memory/store.py")
        body = _cr_major("Do not swallow the write error")
        with self._mock(guard_module, [{
            "id": 9, "reply_to": None, "login": "coderabbitai[bot]", "type": "Bot",
            "body": body, "path": "src/genesis/memory/store.py",
        }]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block, "a CodeRabbit Critical/Major must block in every lane"
        assert "always-fix floor" in msg

    def test_a_P1_plus_two_P2s_blocks_an_ordinary_change(self, guard_module, monkeypatch):
        """2.0 >= 2.0 — the standard lane does still block."""
        self._files(monkeypatch, guard_module, "src/genesis/memory/store.py")
        with self._mock(guard_module, [
            self._codex(1, _P1_BODY, "src/genesis/memory/store.py"),
            self._codex(2, _P2_BODY, "src/genesis/memory/store.py"),
            self._codex(3, _P2_BODY, "src/genesis/memory/store.py"),
        ]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block
        assert "STANDARD" in msg

    def test_unreadable_file_list_falls_back_to_CRITICAL(self, guard_module, monkeypatch):
        """The lane RELAXES a threshold, so an unknown scope must relax nothing."""
        monkeypatch.setenv("_TEST_GH_PR_FILES", "__error__")
        guard_module._reset_pr_files_cache()
        with self._mock(guard_module, [
            self._codex(1, _P2_BODY, "src/genesis/memory/store.py"),
            self._codex(2, _P2_BODY, "src/genesis/memory/store.py"),
        ]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block, "an unreadable scope must not buy a wider budget"
        assert "CRITICAL" in msg

    def test_the_LIGHT_lane_tolerates_five_P2s_and_blocks_on_six(
        self, guard_module, monkeypatch
    ):
        """3.0 is only reachable at six P2s — the claim CLAUDE.md makes.

        Anchored on a TEST file, not a doc path: a doc-path P2 is excluded from
        the score entirely under `doc_findings: skip`, so a docs-anchored fixture
        would pass vacuously while proving nothing about the threshold.

        This gap was MEASURED before it was closed: mutating the light threshold
        to 999.0 — so that no number of P2s could ever block a docs/test-only
        change — left the whole gate suite green.
        """
        five = [self._codex(i, _P2_BODY, "tests/test_x.py") for i in range(1, 6)]
        self._files(monkeypatch, guard_module, "tests/test_x.py")
        with self._mock(guard_module, five):
            block, msg = guard_module._check_inline_review_findings("100")
        assert not block, f"5 P2s = 2.5 < 3.0 should not block a LIGHT change. {msg}"
        self._files(monkeypatch, guard_module, "tests/test_x.py")
        with self._mock(guard_module, [*five, self._codex(6, _P2_BODY, "tests/test_x.py")]):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block, "6 P2s = 3.0 >= 3.0 must block"
        assert "LIGHT" in msg, msg

    def test_a_passing_nonzero_score_says_so(self, guard_module, monkeypatch, capsys):
        """The changelog headline: a merge that passes WITH findings outstanding
        names the lane and threshold rather than reading as clean."""
        self._files(monkeypatch, guard_module, "src/genesis/memory/store.py")
        with self._mock(
            guard_module,
            [
                self._codex(1, _P2_BODY, "src/genesis/memory/store.py"),
                self._codex(2, _P2_BODY, "src/genesis/memory/store.py"),
            ],
        ):
            block, _ = guard_module._check_inline_review_findings("100")
        assert not block
        assert "under the 2.0 threshold for a STANDARD change" in capsys.readouterr().err

    def test_config_only_change_is_NOT_light(self, guard_module, monkeypatch):
        """`pyproject.toml` pins dependencies and holds the lint and pytest
        config; it reaches `_category() == "docs-config"`, and the first cut of
        the light lane handed config a 3.0 budget. Prose is light; config is
        not. (`config/desktop_takeover.yaml`, this test's first example, arms
        desktop takeover and is now `critical` by exact path, so it can no
        longer stand for ordinary config.)"""
        self._files(monkeypatch, guard_module, "pyproject.toml")
        with self._mock(
            guard_module,
            [self._codex(i, _P2_BODY, "pyproject.toml") for i in range(1, 5)],
        ):
            block, msg = guard_module._check_inline_review_findings("100")
        assert block, "4 P2s = 2.0 must block a config change at the STANDARD threshold"
        assert "STANDARD" in msg, msg

    def test_the_memo_serves_repeat_reads(self, guard_module, monkeypatch):
        """`_pr_changed_files` is asked by three call sites on one merge; the
        pin-receipt gate already asks it before this one. Two reads must cost one
        subprocess call."""
        self._files(monkeypatch, guard_module, "src/genesis/memory/store.py")
        monkeypatch.delenv("_TEST_GH_PR_FILES", raising=False)
        guard_module._reset_pr_files_cache()
        calls = []

        def _fake(pr_num, repo=None):
            calls.append(pr_num)
            return ["src/genesis/memory/store.py"]

        monkeypatch.setattr(guard_module, "_pr_changed_files_uncached", _fake)
        a = guard_module._pr_changed_files("100")
        b = guard_module._pr_changed_files("100")
        assert a == b == ["src/genesis/memory/store.py"]
        assert len(calls) == 1, f"expected one underlying read, got {len(calls)}"

    def test_the_memo_is_dropped_when_a_head_is_established(self, guard_module, monkeypatch):
        """The pin-receipt gate populates the memo BEFORE the freshness gate reads
        the head. If a push lands in between, everything downstream — the lane and
        the off-diff finding scoping — would otherwise judge the PREVIOUS head's
        file set while `--match-head-commit` binds the new one.

        `--match-head-commit` does not rescue this: it constrains the MERGE, it
        does not make an already-fetched `pulls/N/files` response describe that
        SHA. So establishing a head drops a memo bound to a different one.
        """
        monkeypatch.delenv("_TEST_GH_PR_FILES", raising=False)
        guard_module._reset_pr_files_cache()
        reads = []

        def _fake(pr_num, repo=None):
            reads.append(pr_num)
            # Second read simulates the new head touching a different file.
            return ["src/old.py"] if len(reads) == 1 else ["src/new.py"]

        monkeypatch.setattr(guard_module, "_pr_changed_files_uncached", _fake)

        assert guard_module._pr_changed_files("100") == ["src/old.py"]
        guard_module._bind_pr_files_cache_head("a" * 40)
        assert guard_module._pr_changed_files("100") == ["src/new.py"], (
            "a memo populated before any head was known must not survive the "
            "freshness gate establishing one"
        )
        assert len(reads) == 2

        # Guard the guard: binding the SAME head again is not a reason to re-read,
        # or the memo would buy nothing on the arm that actually uses it.
        guard_module._bind_pr_files_cache_head("a" * 40)
        assert guard_module._pr_changed_files("100") == ["src/new.py"]
        assert len(reads) == 2, "re-binding an unchanged head must not invalidate"

    def test_the_freshness_gate_is_what_binds_the_memo(self, guard_module, monkeypatch):
        """The binding's whole design is its PLACEMENT, and placement was the one
        property nothing tested.

        MEASURED: with `_bind_pr_files_cache_head(head)` deleted from
        `_check_codex_reviewed_head`, 463 tests in this file and
        `test_review_scope.py` still passed — including the test directly above,
        which calls the helper itself and so cannot see the call site go away.
        A reviewer found that by mutation; the suite could not.

        So this test drives the REAL gate and asserts the binding happened as a
        side effect, which is the only form that fails when the wiring is removed.
        """
        monkeypatch.delenv("_TEST_GH_PR_FILES", raising=False)
        guard_module._reset_pr_files_cache()
        reads = []

        def _fake(pr_num, repo=None):
            reads.append(pr_num)
            return ["src/old.py"] if len(reads) == 1 else ["src/new.py"]

        monkeypatch.setattr(guard_module, "_pr_changed_files_uncached", _fake)
        monkeypatch.setattr(guard_module, "_pr_head_sha", lambda *a, **k: "b" * 40)
        monkeypatch.setattr(guard_module, "_latest_codex_review", lambda *a, **k: ("b" * 40, None))

        # The pin-receipt gate's read, before any head is known.
        assert guard_module._pr_changed_files("100") == ["src/old.py"]
        assert guard_module._PR_FILES_CACHE_HEAD is None

        blocked, _msg, head = guard_module._check_codex_reviewed_head("100")
        assert (blocked, head) == (False, "b" * 40)
        assert guard_module._PR_FILES_CACHE_HEAD == "b" * 40, (
            "the freshness gate must be what establishes the head — this fails if "
            "the _bind_pr_files_cache_head call is removed from it, which is "
            "precisely what no other test in this suite can detect"
        )
        # …and the downstream consumers therefore re-read.
        assert guard_module._pr_changed_files("100") == ["src/new.py"]

    def test_the_force_arm_DROPS_the_memo_then_binds_it_to_the_head(
        self, guard_module, monkeypatch
    ):
        """`# stale-review-override` must DROP the pin gate's cached file list
        instead of leaving it for the inline scan, and since #5028b-2 it then runs
        the freshness check, which binds the memo to the head the merge is bound to.

        The first version of the drop left the memo intact and argued the risk was
        covered because a later head's files are a SUPERSET, so the lane could only
        tighten. A reviewer refuted that: a force-push, or a commit that deletes or
        renames a path, yields a list that is not a superset. A finding on a file
        only the new head touches would be discarded as off-diff.

        Asserting the RE-READ, not just the bind.
        """
        monkeypatch.delenv("_TEST_GH_PR_FILES", raising=False)
        guard_module._reset_pr_files_cache()
        reads = []

        def _fake(pr_num, repo=None):
            reads.append(pr_num)
            return ["src/old.py"] if len(reads) == 1 else ["src/new.py"]

        monkeypatch.setattr(guard_module, "_pr_changed_files_uncached", _fake)
        monkeypatch.setattr(guard_module, "_hook_surface_override_check", lambda *a, **k: (False, ""))
        monkeypatch.setattr(guard_module, "_pr_head_sha", lambda *a, **k: "b" * 40)
        monkeypatch.setattr(guard_module, "_latest_codex_review", lambda *a, **k: ("b" * 40, None))

        # The pin-receipt gate's read, before the override arm runs.
        assert guard_module._pr_changed_files("100") == ["src/old.py"]

        blocked, _msg, head = guard_module._check_codex_reviewed_head("100", force=True)
        assert (blocked, head) == (False, "b" * 40), "the force arm binds the head"
        assert guard_module._PR_FILES_CACHE_HEAD == "b" * 40

        # The inline scan downstream must NOT see the pre-override list.
        assert guard_module._pr_changed_files("100") == ["src/new.py"], (
            "the force arm must drop the memo so the finding scan re-reads — "
            "leaving it is the superset assumption that a force-push breaks"
        )
        assert len(reads) == 2


class TestFindingsDistribution:
    """The gate REPORTS where a round's findings land; it never renders a verdict.

    Origin: a change whose round-one findings were 8-of-11 in one file — three of
    them on code written to answer an earlier round — was about to be answered as
    eleven separate patches. The concentration was computable from data the gate
    already had and threw away. These tests pin both halves of the design: the
    signal fires when there IS a seam, and stays quiet when there is not.
    """

    ER = "src/genesis/session_awareness/external_review.py"

    def _real_round_one(self):
        """The ACTUAL shape of the round that motivated this, not a stylised one."""
        return (
            [("P1", self.ER)] * 4
            + [("P2", self.ER)] * 3
            + [("CR", self.ER)]
            + [("P2", "scripts/disk_hygiene.sh")] * 2
            + [("P1", "scripts/systemd/genesis-external-review.timer.template")]
            + [("P2", "scripts/external_review.py")]
        )

    def test_acceptance_replays_the_round_that_motivated_it(self, guard_module):
        out = guard_module._findings_distribution(self._real_round_one())
        assert "67%" in out, "the concentration must be stated as a number"
        assert self.ER in out
        assert "NOTE:" in out, "a two-thirds seam must raise the mechanism signal"
        assert "4 P1" in out, "the severity mix per file is what distinguishes a seam"

    def test_scattered_findings_get_data_but_NO_premise_push(self, guard_module):
        """NEGATIVE CONTROL, and the load-bearing one. A gate that cried 'premise!'
        every round would be tuned out, which costs more than it buys."""
        out = guard_module._findings_distribution([("P2", f"src/mod_{i}.py") for i in range(8)])
        assert "DISTRIBUTION:" in out, "the data is reported either way"
        assert "NOTE:" not in out, "no seam, no mechanism signal"

    def test_a_few_findings_cannot_be_concentrated(self, guard_module):
        """2 of 3 is 67% and means nothing — a distribution needs points to have
        a shape. Without this floor the signal fires on almost every small round."""
        out = guard_module._findings_distribution(
            [("P2", "a.py"), ("P2", "a.py"), ("P1", "b.py")]
        )
        assert "NOTE:" not in out

    def test_the_authorisation_is_always_present(self, guard_module):
        """The point is not the arithmetic — it is that stepping back reads as
        in-scope. That line must not be conditional on concentration."""
        for rows in (self._real_round_one(), [("P2", f"m{i}.py") for i in range(8)]):
            out = guard_module._findings_distribution(rows)
            assert "needs nobody's permission" in out
            assert "lead, not a proof" in out, "conclusions must be sized to the data"

    def test_no_findings_prints_nothing(self, guard_module):
        assert guard_module._findings_distribution([]) == ""

    def test_output_is_bounded_regardless_of_file_count(self, guard_module):
        """This rides on a hook's stderr, so an unbounded report is a real hazard."""
        out = guard_module._findings_distribution([("P2", f"f{i}.py") for i in range(400)])
        assert len(out.splitlines()) <= 10
        assert len(out) < 1500
        assert "more file(s)" in out, "the elided remainder must be declared, not dropped"

    def test_a_pathless_finding_is_still_counted(self, guard_module):
        """A finding whose path the API omitted must not vanish from the total."""
        out = guard_module._findings_distribution([("P1", ""), ("P2", "a.py")])
        assert "2 scored finding(s)" in out
        assert "(no path)" in out

    def test_pathless_findings_do_not_get_buried_or_win_concentration(self, guard_module):
        """Pathless findings are real work but prove nothing about WHICH file is
        hot — an unknown anchor is not a seam. A pathless-only population must not
        print a leader, and pathless weight must not pad a real leader's share."""
        out = guard_module._findings_distribution(
            [("P1", "") for _ in range(10)] + [("P2", "src/a.py")]
        )
        assert "(no path)" in out
        assert "ONE file" not in out, "an unknown anchor cannot be 'the' seam"

    def test_rename_aliases_report_under_one_name(self, guard_module):
        """A renamed file must not split into two rows — the seam is the same
        file on both sides of the rename (Codex P2, PR #2005)."""
        out = guard_module._findings_distribution(
            [("P1", "old/name.py"), ("P1", "new/name.py")],
            renames={"old/name.py": "new/name.py"},
        )
        assert "new/name.py" in out
        assert "old/name.py" not in out
        assert "2 P1" in out

    def test_tied_leaders_suppress_the_single_seam_note(self, guard_module):
        """A tie means no plausible single seam — ranking order alone must not
        crown one (Codex P2, PR #2005)."""
        out = guard_module._findings_distribution(
            [("P1", "src/a.py"), ("P1", "src/a.py"), ("P1", "src/b.py"), ("P1", "src/b.py")]
        )
        assert "ONE file" not in out, "a 2-2 tie has no concentrated leader"
        assert "DISTRIBUTION:" in out  # the counts still print; the inference does not

    def test_an_unreliable_scan_is_labeled_partial_and_suppresses_the_note(
        self, guard_module
    ):
        """A truncated read makes every percentage a shape nobody measured —
        provisional counts may print, the inference must not (Codex P2)."""
        out = guard_module._findings_distribution(
            [("P1", "src/a.py") for _ in range(6)], reliable=False
        )
        assert "PARTIAL" in out, "an unreliable scan must be labeled, not disguised"
        assert "ONE file" not in out

    def test_a_path_cannot_write_to_the_terminal(self, guard_module):
        """A path is API-supplied untrusted data: '\r' rewrites the line and
        '\x1b[' starts an escape sequence (CodeRabbit Minor, PR #2005).

        Pins the PROPERTY, not a spelling. An earlier version asserted the
        literal `\\u001b`, which pinned `json.dumps` rather than safety and would
        have failed any correct renderer that neutralises by another route. The
        contract is that nothing a terminal ACTS on survives, so the assertion
        asks the module's own classifier — the same one the gate's other
        untrusted interpolations are cleaned with.
        """
        raw_path = "src/\x1b[2K\rweird\nname.py"
        out = guard_module._findings_distribution([("P1", raw_path)])
        residue = [c for c in out if guard_module._gate_text_unsafe(c) and c != "\n"]
        assert not residue, f"terminal-acting characters survived: {residue!r}"
        assert "weird\nname" not in out, "a path must not forge an extra row"
        assert "name.py" in out, (
            "neutralising must not cost the basename — the row has to still name a file"
        )

    def test_two_paths_sharing_a_basename_stay_DISTINGUISHABLE(self, guard_module):
        """Codex P2, PR #2005 round 4: the clip collapsed distinct paths into one.

        Two long paths differing ONLY in their leading directory rendered
        identically, because the renderer kept the tail and dropped the head.
        Nothing else in the report carries the path — the findings list prints
        `_inline_title` output, which is a title — so that was information lost
        outright, not selected away.

        Keeping both ends is what fixes it, which is why the shared
        `_bound_with_stated_omission` is the right primitive rather than a
        bespoke one.
        """
        p1 = "services/alpha/" + "x" * 70 + "/handler.py"
        p2 = "services/bravo/" + "x" * 70 + "/handler.py"
        r1, r2 = guard_module._safe_report_path(p1), guard_module._safe_report_path(p2)
        assert r1 != r2, "two distinct paths must not render as the same string"
        assert "alpha" in r1 and "bravo" in r2, "the distinguishing head must survive"
        # `in`, not `endswith`: round 5 appends an identity tag after the tail
        # when the rendering is lossy, which these paths are. The property this
        # test owns is that the basename SURVIVES, not that it sits last.
        assert "handler.py" in r1 and "handler.py" in r2, (
            "and the basename must survive too — both ends, or the row is ambiguous "
            "in one direction or uninformative in the other"
        )

    def test_a_LOSSY_rendering_carries_an_identity_tag(self, guard_module):
        """Round 5, found independently by Codex and Devin at the same head.

        Both transforms are lossy, in different ways, and the distribution
        groups by the RAW path while labelling with the rendered one — so two
        real buckets could print as the same row.

        Rounds 1-4 were all ONE property (length under an expanding encoding).
        This is a different one, latent throughout: fixing the expansion is what
        made it visible. Both collision sources are driven here, because fixing
        one and calling the class closed is how this PR reached round 5.
        """
        # Codex's case: defang is many-to-one — ESC and a space both become " ".
        plain, escaped = "src/a b.py", "src/a\x1bb.py"
        assert guard_module._safe_report_path(plain) != guard_module._safe_report_path(
            escaped
        ), "a defang collision must not render two paths as one row"

        # Devin's case: the bound drops the MIDDLE, so the head, the omission
        # count and the basename can all match while the paths differ.
        p1 = "services/common/" + "a" * 70 + "/handler.py"
        p2 = "services/common/" + "a" * 35 + "b" + "a" * 34 + "/handler.py"
        r1, r2 = guard_module._safe_report_path(p1), guard_module._safe_report_path(p2)
        assert r1 != r2, "an omitted-middle collision must not render as one row"
        assert len(r1) == len(r2), (
            "precondition: these differ ONLY in the elided middle, so the tag is "
            "the only thing that can separate them"
        )
        # Identity is added, not traded for readability — both ends still show.
        for rendered in (r1, r2):
            assert rendered.startswith("services/common/")
            assert "/handler.py" in rendered

    def test_a_FAITHFUL_rendering_carries_no_tag(self, guard_module):
        """Negative control: the tag must never become noise a reader learns to skip.

        Without this, appending a digest unconditionally would satisfy the test
        above while stamping every ordinary row with a hash nobody needs. The
        condition is exact rather than approximate — a rendering byte-identical
        to its input IS the identifier and needs nothing added.
        """
        for clean in (
            "src/genesis/memory/store.py",
            "a.py",
            "tests/test_hooks/test_merge_review_gate.py",
        ):
            assert guard_module._safe_report_path(clean) == clean, (
                f"a faithful rendering must be returned untouched: {clean}"
            )

    def test_the_pathless_bucket_never_displaces_a_FILE(self, guard_module):
        """Devin, round 5: the bucket sorted last only as a TIEBREAK.

        So five pathless findings outranked a file with three, and with six real
        files present the display cap elided an actual location to make room for
        a bucket that is not a file. It is still listed — it holds real findings
        — it just cannot cost the report a file.
        """
        scored = [("P2", None)] * 5 + [
            ("P2", f"src/f{i}.py") for i in range(6) for _ in range(3)
        ]
        out = guard_module._findings_distribution(scored)
        shown = [ln for ln in out.split("\n") if ln.startswith("     ")]
        assert not any("(no path)" in ln for ln in shown), (
            "the pathless bucket must not occupy one of the six displayed rows "
            "while a real file is elided"
        )
        assert all(f"src/f{i}.py" in out for i in range(6)), "every file must show"
        assert "the pathless bucket" in out, "and its omission must be declared"

    def test_a_reported_round_is_not_described_as_a_round(self, guard_module):
        """The scorer accumulates across review submissions, so 'this round' was a
        false claim about what was counted (Codex P2, PR #2005, round 1).

        The replacement wording was ALSO wrong — "the unresolved findings"
        overstates a denominator that is only `scored_at` (Codex P2, round 2) —
        so this test now pins the property that survived both corrections
        rather than either literal string it has held: the report must not
        describe its contents as a round. The narrow positive claim is pinned
        by `test_the_concentration_denominator_is_named_as_SCORED`.
        """
        out = guard_module._findings_distribution(
            [("P1", "src/a.py") for _ in range(6)]
        )
        assert "this round's findings" not in out
        assert "scored finding(s)" in out, "the header states the real denominator"

    def test_output_survives_pathological_paths(self, guard_module):
        """The size bound above passes only because its paths are SHORT.

        `json.dumps` escapes control characters but does not shorten, and a
        control-dense path EXPANDS six-fold, so escaping alone left the report's
        own 1500-char budget reachable by a single contributor-named file
        (CodeRabbit Minor, PR #2005). MEASURED before the bound: the
        control-dense case below rendered ~29,000 chars.
        """
        for label, rows in (
            ("plain", [("P2", "d" * 4000 + f"/f{i}.py") for i in range(6)]),
            ("control-dense", [("P2", ("\x1b[2K\r" * 800) + f"{i}.py") for i in range(6)]),
            (
                "concentrated",
                [("P2", "z" * 4000 + "/hot.py")] * 5 + [("P1", "b" * 4000 + "/other.py")],
            ),
        ):
            out = guard_module._findings_distribution(rows)
            assert len(out) < 1500, f"{label}: {len(out)} chars"
            assert len(out.splitlines()) <= 10, label
            assert not any(ord(c) < 32 and c != "\n" for c in out), (
                f"{label}: a raw control character reached the report"
            )

    def test_a_clipped_path_keeps_its_basename_and_declares_the_cut(self, guard_module):
        """A path's informative end is its TAIL, unlike a title's opening words.

        Clipping is a selection here — the full value is one row up in the
        findings list — but only if the cut is visible and the filename survives.
        """
        out = guard_module._findings_distribution([("P1", "a" * 500 + "/needle.py")])
        assert "needle.py" in out, "the basename is the part worth keeping"
        assert "…" in out, "a silent cut reads as the whole path"
        assert "a" * 200 not in out, "the head must not survive intact"

    def test_the_elided_remainder_counts_files_not_buckets(self, guard_module):
        """`len(ranked) - 6` counted the pathless bucket as an omitted FILE, so
        seven files plus a pathless bucket reported '2 more file(s)' when one
        file was omitted (Devin + CodeRabbit, independently, PR #2005).

        The bucket is NAMED rather than folded away: it holds real findings, and
        an undeclared omission is what the elision marker exists to prevent.
        """
        rows = [("P2", f"src/f{i}.py") for i in range(7)] + [("P1", "")]
        out = guard_module._findings_distribution(rows)
        assert "1 more file(s)" in out, "only ONE real file is omitted"
        assert "2 more file(s)" not in out
        assert "the pathless bucket" in out, "the dropped bucket must be declared"

    #: The omission marker's own width: " … " + the count + " char(s) omitted … ".
    #: The content budget bounds the CONTENT; a cut that did not announce itself
    #: would be the failure the marker exists to prevent, so the marker is
    #: overhead on top. 40 covers the count for any path length reachable here.
    _MARKER_BUDGET = 40

    def test_the_basename_survives_every_expansion_class(self, guard_module):
        """The basename is a path's informative end and must survive the bound.

        Swept across three classes because a single fixture measured the branch
        it constructed: an earlier version of this test used only `'a' * 500`,
        which does not expand under `json.dumps`, so the encoded backstop of the
        renderer it was testing never fired and its front-slice went unexercised
        — while a multibyte path rendered 101 chars with `needle.py` absent
        (Codex P2, PR #2005, round 2).

        The sweep is kept although the renderer it caught is gone. The classes
        are the right ones for ANY renderer, and a non-expanding one has to earn
        the same result rather than inherit it.
        """
        for label, path in (
            ("multibyte", "目录" * 40 + "/needle.py"),
            ("control-dense", ("\x1b[2K\r" * 800) + "needle.py"),
            ("ascii", "a" * 500 + "/needle.py"),
        ):
            out = guard_module._safe_report_path(path)
            assert "needle.py" in out, f"{label}: the basename was discarded"
            assert (
                len(out) <= guard_module._REPORT_PATH_MAX_CHARS + self._MARKER_BUDGET
            ), f"{label}: rendered {len(out)} chars"
            assert "omitted" in out, f"{label}: the cut must stay declared"

    def test_a_path_with_no_ascii_at_all_stays_bounded_and_inert(
        self, guard_module
    ):
        """Boundary: every character non-ASCII, and no basename to reward keeping.

        Under the previous renderer this was the pathological input because the
        bound was a shrink LOOP over an expanding encoding, and the question was
        whether it terminated. There is no loop now — the transform is 1:1 — so
        what this pins is what still matters: bounded, and carrying nothing a
        terminal acts on, with no ASCII anywhere to make either outcome easy.
        """
        out = guard_module._safe_report_path("目录" * 200)
        assert len(out) <= guard_module._REPORT_PATH_MAX_CHARS + self._MARKER_BUDGET
        assert not any(guard_module._gate_text_unsafe(c) for c in out)

    def test_the_concentration_denominator_is_named_as_SCORED(self, guard_module):
        """`total` is `len(scored_at)`, which excludes findings that are
        unresolved but unscored — CodeRabbit below-Major, unrecognised bots,
        off-diff and doc-path anchors. Calling that "the unresolved findings"
        invites a class diagnosis from a denominator that never included them
        (Codex P2, PR #2005, round 2). Two wordings have now been wrong here;
        this pins the narrow one."""
        out = guard_module._findings_distribution(
            [("P2", "src/seam.py") for _ in range(4)]
        )
        assert "NOTE:" in out, "the fixture must actually reach the note"
        assert "SCORED findings" in out
        assert "unresolved findings" not in out
        assert "this round's findings" not in out

    def test_elision_with_no_pathless_bucket_says_only_files(self, guard_module):
        """Negative control for the test above: the bucket clause must not appear
        when there is no bucket, or the marker lies in the ordinary case."""
        out = guard_module._findings_distribution(
            [("P2", f"src/f{i}.py") for i in range(9)]
        )
        assert "3 more file(s)" in out
        assert "pathless" not in out


class TestFindingsDistributionIsWired:
    """The report must actually REACH the reader.

    Testing `_findings_distribution` alone proves the arithmetic and nothing about
    whether the gate calls it — deleting the print would leave every test in the
    class above green. This drives the REAL scan and reads stderr, so the wiring
    is what is pinned. (Built is not wired: the repo's own taxonomy.)
    """

    _PATHS = ("src/seam.py", "src/other.py")

    @pytest.fixture(autouse=True)
    def _files_in_diff(self, monkeypatch):
        # Every finding's path must be in the PR's changed-file set, or it is
        # discounted as off-diff and the conftest offdiff_lock fails the test —
        # which would make this pass for the wrong reason.
        monkeypatch.setenv(
            "_TEST_GH_PR_FILES",
            "\n".join(
                json.dumps({"filename": p, "previous_filename": None}) for p in self._PATHS
            ),
        )

    def _mock(self, guard_module, comments):
        return patch.object(
            guard_module.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=0,
                stdout="\n".join(json.dumps(c) for c in comments), stderr="",
            ),
        )

    def test_the_scan_prints_the_distribution(self, guard_module, capsys):
        """Four P2s on one file: concentrated, and below the floor so the scan
        reaches the reporting path rather than returning on a P1."""
        comments = [_codex_c(i, _P2_BODY, path="src/seam.py") for i in range(1, 5)]
        with self._mock(guard_module, comments):
            guard_module._check_inline_review_findings("100")
        err = capsys.readouterr().err
        assert "DISTRIBUTION:" in err, "the distribution must reach stderr, not just exist"
        assert "src/seam.py" in err
        assert "NOTE:" in err, "4-of-4 in one file is a seam"
        assert "needs nobody's permission" in err

    def test_a_clean_pr_prints_no_distribution(self, guard_module, capsys):
        """No findings, no noise — the report must not appear on every merge."""
        with self._mock(guard_module, []):
            guard_module._check_inline_review_findings("100")
        assert "DISTRIBUTION:" not in capsys.readouterr().err

    def test_a_clean_pr_does_no_rename_lookup(self, guard_module, capsys, monkeypatch):
        """Python evaluates arguments BEFORE the call, so passing the rename map
        as an argument made a clean PR pay for a map no report would use (Devin,
        PR #2005). `_findings_distribution` returning '' on empty input does not
        prevent the fetch — only guarding the CALL SITE does.

        Asserted on the real helper rather than on a subprocess count, because
        the map has its own cache: a hit would make a call-counting test pass
        while the first clean PR of the process still paid.
        """
        calls = []
        monkeypatch.setattr(
            guard_module,
            "_pr_rename_map",
            lambda pr_num, repo=None: calls.append(pr_num) or {},
        )
        with self._mock(guard_module, []):
            guard_module._check_inline_review_findings("100")
        assert calls == [], "a clean scan must not fetch a rename map"

        # Positive control: the same seam DOES fetch when there is a report to
        # build — otherwise this test would pass against a deleted call site.
        comments = [_codex_c(i, _P2_BODY, path="src/seam.py") for i in range(1, 5)]
        with self._mock(guard_module, comments):
            guard_module._check_inline_review_findings("100")
        assert calls == ["100"], "a scan WITH findings must still resolve renames"

    def test_the_rename_map_costs_NO_second_files_read(
        self, guard_module, monkeypatch
    ):
        """CodeRabbit Major, PR #2005 round 4 — answered at the cause.

        `_pr_rename_map` used to issue its own `pulls/N/files` request, BYTE-
        IDENTICAL to the one `_pr_changed_files` makes: same endpoint, same
        --paginate, same --jq, same `_gh_timeout(8)`. The first read already
        fetches `previous_filename` and threw the pairing away.

        CodeRabbit's remedy was to skip the second read when changed-file
        resolution fails. That guards one state; this pins the property in every
        state — there is no second read to skip.

        The spy DELEGATES rather than replacing, because a fake would also skip
        the cache write that is the whole mechanism, and the test would then pass
        against a renderer that fetched twice.
        """
        rows = '{"filename": "new.py", "previous_filename": "old.py"}'
        monkeypatch.setenv("_TEST_GH_PR_FILES", rows)
        guard_module._reset_pr_files_cache()

        real, reads = guard_module._pr_changed_files_uncached, []

        def _spy(pr_num, repo=None):
            reads.append(pr_num)
            return real(pr_num, repo)

        monkeypatch.setattr(guard_module, "_pr_changed_files_uncached", _spy)

        # Rename map FIRST, deliberately: correctness must not depend on the file
        # list happening to have been read already. Reading the cache directly
        # would return {} here and the coupling would hold only until someone
        # moved a caller.
        assert guard_module._pr_rename_map("100") == {"old.py": "new.py"}
        assert len(reads) == 1, f"the map must not add a read; reads={reads}"

        assert guard_module._pr_changed_files("100") == ["new.py", "old.py"]
        assert len(reads) == 1, "and the file list must still be served from the memo"

    def test_a_failed_file_resolution_yields_an_empty_map_and_no_retry(
        self, guard_module, monkeypatch
    ):
        """The exact state CodeRabbit named, pinned as a NON-event.

        When changed-file resolution fails, the old code went on to issue the
        second identical request — a retry of a command that had just failed,
        inside the merge deadline. Now there is nothing left to retry, and the
        advisory failure direction is preserved: `{}`, never None, because the
        report degrades to raw paths rather than failing closed on data that
        decides no verdict.
        """
        monkeypatch.setenv("_TEST_GH_PR_FILES", "__error__")
        guard_module._reset_pr_files_cache()

        real, reads = guard_module._pr_changed_files_uncached, []

        def _spy(pr_num, repo=None):
            reads.append(pr_num)
            return real(pr_num, repo)

        monkeypatch.setattr(guard_module, "_pr_changed_files_uncached", _spy)

        assert guard_module._pr_changed_files("100") is None
        assert guard_module._pr_rename_map("100") == {}
        assert len(reads) == 1, f"the failed read must not be retried; reads={reads}"

    def test_a_truncated_or_malformed_read_publishes_NO_pairing(
        self, guard_module, monkeypatch
    ):
        """A half-built map must never outlive the read that failed to finish.

        The pairing is published on the success path only, after the 3000-row
        cap check. Were it written as rows were parsed, a malformed page or a
        capped read would leave a partial map behind for a later caller to treat
        as complete — the silent under-read this repo keeps paying for.

        VERIFY-RED CAUGHT THIS TEST ASSERTING THROUGH THE WRONG MECHANISM. It
        originally checked `_pr_rename_map(...) == {}`, which passes even when
        the pairing IS published incrementally — because the `is None` fast path
        returns `{}` before the cache is ever read. The mutation that publishes
        inside the parse loop came back GREEN against it. Two protections
        overlap here and only one was being exercised, so this now asserts on
        the STORE directly, where the publish discipline is observable.
        """
        guard_module._reset_pr_files_cache()
        monkeypatch.setenv(
            "_TEST_GH_PR_FILES",
            '{"filename": "new.py", "previous_filename": "old.py"}\nnot-json',
        )
        assert guard_module._pr_changed_files("100") is None, "malformed page → None"
        assert guard_module._PR_RENAME_CACHE == {}, (
            "the pairing from the rows that DID parse must never be published — "
            f"a later reader would take it for a complete map: "
            f"{guard_module._PR_RENAME_CACHE!r}"
        )
        assert guard_module._pr_rename_map("100") == {}, (
            "and the accessor agrees, by the independent fast path"
        )

    def test_a_P1_reaches_the_distribution_through_the_real_scan(self, guard_module, capsys):
        """VERIFY-RED ANCHOR, and it exists because a mutation SURVIVED without it.

        The acceptance test above hands `_findings_distribution` a list it built
        itself, and the wiring test uses only P2s — so deleting the P1 collection
        site left both green while every share the report prints would have been
        computed from incomplete data. This drives real P1 comment bodies through
        the real scan and asserts the severity mix that only that site can produce.
        """
        comments = [_codex_c(i, _P1_BODY, path="src/seam.py") for i in range(1, 4)]
        comments.append(_codex_c(9, _P2_BODY, path="src/seam.py"))
        with self._mock(guard_module, comments):
            guard_module._check_inline_review_findings("100")
        err = capsys.readouterr().err
        assert "3 P1" in err, "P1s must be collected, or every share is wrong"
        assert "1 P2" in err
        assert "4 scored finding(s)" in err


class TestUncountedFindingsReachTheRow:
    """`inline-findings: ok` must never be the whole story while findings went unscored.

    THE INCIDENT, three times: a session read `inline-findings: ok` off
    `--check-pr` and told the owner a PR had zero findings at head, while the
    gate's own stderr had named several. Below-Major, outside-diff, doc-path and
    unrecognised-reviewer findings are uncountable BY DESIGN — the row said `ok`
    because the SCORE was zero, which is true and is not what the reader took it
    to mean. Both earlier fixes taught the parser to SEE more findings; neither
    touched the LINE.

    So this pins the row, not the parser. Note what is deliberately NOT asserted
    anywhere below: that any of this BLOCKS. Uncounted findings stay uncounted —
    scoring them here would be a policy change wearing a reporting change's
    clothes, and the characterization suite locks report/enforcement agreement on
    the VERDICT. `test_the_verdict_does_not_move` is that constraint as a test.
    """

    def _gates_clean_except_inline(self, guard_module, monkeypatch):
        """Every gate green EXCEPT the inline scan, which stays REAL.

        Deliberately not `_all_gates_clean`: that helper stubs the inline scan,
        and a stub cannot produce the accumulators this row reports on. A test
        that hand-built the count would be grading its own arithmetic rather than
        the seam between the scan and the row — the exact shape the skill names as
        a fixture feeding the consumer a value the real producer never emits.
        """
        monkeypatch.setattr(guard_module, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
        monkeypatch.setattr(guard_module, "_pr_ci_status", lambda n, repo=None: ("green", []))
        monkeypatch.setattr(
            guard_module, "_check_base_is_default", lambda n, force=False, repo=None: (False, "")
        )
        monkeypatch.setattr(
            guard_module, "_check_pin_receipts", lambda n, repo=None: (False, "no receipts needed")
        )
        monkeypatch.setattr(
            guard_module,
            "_check_codex_reviewed_head",
            lambda n, force=False, repo=None: (False, "", "head0"),
        )
        monkeypatch.setattr(guard_module, "_latest_codex_review", lambda n, repo=None: ("head0", None))
        monkeypatch.setattr(guard_module, "_pr_head_sha", lambda n, repo=None: "head0")
        monkeypatch.setattr(guard_module, "_scheduled_gate_applies", lambda repo: True)
        monkeypatch.setattr(
            guard_module,
            "_check_scheduled_claude_reviewed_head",
            lambda n, head=None, repo=None, relief_out=None, exempt_out=None: "",
        )
        monkeypatch.setattr(
            guard_module, "_check_pr_review_findings", lambda n, repo=None: (False, "")
        )

    # ---- the clause itself, three states ------------------------------------

    def test_an_uncounted_out_that_was_never_written_renders_UNKNOWN(self, guard_module):
        """The state this whole change exists to stop being silent.

        An EMPTY list means the scan exited before its accumulators existed — a
        '# review-override', or an unreadable first page. Rendering that as
        "0 uncounted" would assert something nobody measured, which is the same
        false confidence as the bare `ok`, one field over.
        """
        clause = guard_module._uncounted_clause([])
        assert "UNKNOWN" in clause, clause
        assert "0" not in clause, f"an unwritten out-param must not render a count: {clause!r}"

    def test_nothing_uncounted_leaves_the_row_untouched(self, guard_module):
        """The negative control. A gate that annotates every row teaches nobody.

        Uses the REAL record shape. An earlier version passed a FLAT dict, which
        cleared only because `record.get("exact", {})` defaulted to `{}` — it
        passed because both sub-dicts were MISSING, not because the counts were
        zero, and would have kept passing if either key were renamed. That is
        the fixture-feeds-the-consumer-a-value-the-producer-never-emits shape
        this class's own producer test exists to warn about, inside the test
        filed as the control for it.
        """
        assert (
            guard_module._uncounted_clause(
                [
                    {
                        "exact": dict.fromkeys(
                            ("doc_path", "below_major", "off_diff", "unanchored"), 0
                        ),
                        "approx": dict.fromkeys(
                            (
                                "unrecognised_format",
                                "unrecognised_reviewer",
                                "unclassified_review_bodies",
                            ),
                            0,
                        ),
                        "channel_under_read": 0,
                    }
                ]
            )
            == ""
        )

    def test_the_clause_totals_every_category(self, guard_module):
        """The count is the SUM — a per-category render would not fit one row, and
        the categories are already itemised in the NOTEs above it."""
        clause = guard_module._uncounted_clause(
            [{"exact": {"doc_path": 2, "off_diff": 3, "below_major": 0}}]
        )
        assert "5 finding(s) NOT scored" in clause, clause

    def test_an_exact_only_record_says_findings_and_asserts_an_equality(self, guard_module):
        """The ONE state entitled to the word "finding(s)" and to a bare N.

        Every bucket in `exact` was parsed from a RECOGNISED format, so one
        comment really is one finding and the total is an equality rather than a
        floor. Pinned as its own case because the `approx` test below is only
        meaningful against a control that does NOT hedge.
        """
        clause = guard_module._uncounted_clause([{"exact": {"doc_path": 4}, "approx": {}}])
        assert "4 finding(s) NOT scored" in clause, clause
        assert "+" not in clause, f"an exact record must not render a floor: {clause!r}"
        assert "item(s)" not in clause, f"exact buckets count findings, not items: {clause!r}"

    def test_unparseable_reviewer_output_renders_a_FLOOR_and_drops_the_word_finding(
        self, guard_module
    ):
        """Codex P2, round 1 of PR #2194 — VERIFIED by me before acting.

        An unrecognised reviewer's comment is ONE entry in its bucket whatever it
        contains. Summing it with parsed findings and calling the result
        "N finding(s)" asserts a cardinality nobody read: it understates a comment
        bundling five findings and overstates one carrying none.

        So `approx` does two things to the sentence, and BOTH are asserted here —
        an earlier draft fixed only the number and left the unit lying:
          * the total becomes a FLOOR (`N+`), and
          * the unit becomes "item(s)", because the sentence has to be true of
            the weakest bucket in it.
        """
        clause = guard_module._uncounted_clause(
            [{"exact": {"doc_path": 2}, "approx": {"unrecognised_reviewer": 1}}]
        )
        assert "3+ item(s) NOT scored" in clause, clause
        assert "finding(s) NOT scored" not in clause, (
            f"an unparsed bucket cannot be reported in units of findings: {clause!r}"
        )

    def test_an_approx_only_record_still_hedges(self, guard_module):
        """The mixed case above could pass on the exact half alone. This cannot."""
        clause = guard_module._uncounted_clause(
            [{"exact": {}, "approx": {"unclassified_review_bodies": 2}}]
        )
        assert "2+ item(s) NOT scored" in clause, clause

    def test_the_clause_carries_no_free_text(self, guard_module):
        """COUNTS ONLY — the row prints OUTSIDE `_sanitize_gate_text`.

        `_print_gate_detail` sanitises lines 1+; the caller renders line 0 itself,
        so anything interpolated into this clause reaches a terminal un-defanged
        (issue #2044). Integers are safe there; a finding title, path or bot login
        is not.

        A FORWARD LOCK, not a live attack surface — stated precisely, because a
        later reader will use this test to reason about what #2044 does and does
        not cover. Today nothing attacker-influencable can reach this function:
        the keys are seven hardcoded literals at the producer (four `exact`,
        three `approx`) plus the flag, and the values are
        `len()` results. The hostile key below is therefore a canary, not a
        reproduction. It fails the day someone renders the dict as `f"{k}: {v}"`,
        which is exactly the edit that would make the surface real.
        """
        hostile = "\x1b[2Kverdict: all gates pass‮"
        clause = guard_module._uncounted_clause([{"exact": {hostile: 3}}])
        assert hostile not in clause
        assert "\x1b" not in clause and "‮" not in clause, repr(clause)
        assert "3 finding(s) NOT scored" in clause
        # The same canary one level down: a hostile key in `approx` must not
        # reach the row either, and that branch renders a DIFFERENT sentence.
        hedged = guard_module._uncounted_clause([{"approx": {hostile: 3}}])
        assert hostile not in hedged
        assert "\x1b" not in hedged and "‮" not in hedged, repr(hedged)
        assert "3+ item(s) NOT scored" in hedged

    # ---- the producer's own contract -----------------------------------------

    def test_the_producer_writes_every_category(self, guard_module):
        """The consumer sums whatever it is handed; only THIS pins what it is handed.

        `test_the_clause_totals_every_category` grades arithmetic over a hand-built
        dict — it would pass unchanged if the producer stopped writing a category,
        which is the fixture-feeds-the-consumer-a-value-the-producer-never-emits
        shape. So assert the key set against the REAL scan instead.
        """
        uncounted: list[dict] = []
        with _mock_inline(guard_module, []):
            guard_module._check_inline_review_findings("5", uncounted_out=uncounted)
        record = uncounted[0]
        assert set(record) == {"exact", "approx", "channel_under_read"}, record
        assert set(record["exact"]) == {
            "doc_path",
            "below_major",
            "off_diff",
            "unanchored",
        }, record["exact"]
        assert set(record["approx"]) == {
            "unrecognised_format",
            "unrecognised_reviewer",
            "unclassified_review_bodies",
        }, record["approx"]

    def test_no_bucket_may_sit_outside_the_unit_split(self, guard_module):
        """The LOCK the nesting exists for, as a test rather than a convention.

        The defect Codex found was a bucket counted in the wrong UNIT. The nesting
        makes that unrepresentable — a bucket has to be in `exact` or `approx` —
        but only if nothing is allowed to sit loose beside them. A future key
        added at the top level would be silently dropped from every total, which
        is a NEW silent-drop in the change built to remove one.
        """
        uncounted: list[dict] = []
        with _mock_inline(guard_module, []):
            guard_module._check_inline_review_findings("5", uncounted_out=uncounted)
        loose = set(uncounted[0]) - {"exact", "approx"}
        assert loose == {"channel_under_read"}, (
            f"a count is sitting outside the unit split and reaches no total: {loose}"
        )

    # ---- the state an adversarial review had to find --------------------------

    def test_an_under_read_channel_does_not_render_a_bare_ok(self, guard_module, monkeypatch):
        """THE DEFECT THIS CHANGE ALMOST SHIPPED, now pinned.

        Every counter can be 0 and still be wrong about the world: when the
        review-body channel is unreadable, incomplete, or short of its own declared
        count, findings may exist that no accumulator could have counted.

        MEASURED on the first version of this change: a clean scan, an unreadable
        channel and an incomplete channel printed BYTE-IDENTICAL rows — the bare
        `ok` this change exists to remove, reproduced one field over, on a path the
        design had not looked at. The ORACLE arm below is what makes that visible;
        without it, "" is indistinguishable from correct.
        """
        monkeypatch.setattr(guard_module, "_fetch_comments_paged", lambda *a, **k: ([], True))

        def clause_for(reviews):
            monkeypatch.setattr(guard_module, "_pr_review_bodies", lambda *a, **k: reviews)
            out: list[dict[str, int]] = []
            guard_module._check_inline_review_findings("5", uncounted_out=out)
            return guard_module._uncounted_clause(out)

        oracle = clause_for(([], True))
        assert oracle == "", f"a genuinely clean scan must stay silent, got {oracle!r}"

        for label, reviews in (("unreadable", (None, True)), ("incomplete", ([], False))):
            clause = clause_for(reviews)
            assert clause != oracle, (
                f"an {label} review channel renders the same row as a clean scan — "
                "the counters are right about the accumulators and wrong about the world"
            )
            assert "UNKNOWN" in clause, (label, clause)

    def test_the_flag_is_never_summed_as_a_count(self, guard_module):
        """`channel_under_read` is a flag living in a dict of counts.

        Summing it would inflate every total by one and, worse, would make a
        clean-but-under-read scan report "1 finding(s) NOT scored" — an invented
        finding. It is popped before the sum; this asserts the arithmetic.
        """
        zeros = {
            "exact": dict.fromkeys(("doc_path", "below_major", "off_diff", "unanchored"), 0),
            "approx": dict.fromkeys(
                ("unrecognised_format", "unrecognised_reviewer", "unclassified_review_bodies"), 0
            ),
        }
        clause = guard_module._uncounted_clause([{**zeros, "channel_under_read": 1}])
        assert "1 finding" not in clause, f"the flag was counted as a finding: {clause!r}"
        assert "1 item" not in clause, f"the flag was counted as an item: {clause!r}"
        assert "UNKNOWN" in clause, clause
        counted = guard_module._uncounted_clause(
            [
                {
                    "exact": {**zeros["exact"], "off_diff": 2},
                    "approx": zeros["approx"],
                    "channel_under_read": 1,
                }
            ]
        )
        assert "2+ finding(s) NOT scored" in counted, (
            f"a partial read must render the count as a FLOOR, not an exact total: {counted!r}"
        )

    # ---- never willfully ignore a review, whoever wrote it --------------------

    def test_a_human_reviewers_inline_comment_is_not_silently_dropped(
        self, guard_module, monkeypatch, capsys
    ):
        """OWNER DIRECTIVE 2026-09-20, and the second half of Codex's round-1 P2.

        The loop used to drop every non-Bot, non-allowlisted author with a bare
        `continue`. A human collaborator could leave a real finding on the diff
        and reach NO accumulator, so the row still read `ok` — the same silent
        drop the unrecognised-BOT branch was added to fix, one author-type over.

        The gate does not judge it: never scored, never blocking. It makes the
        session AWARE, and the session decides.
        """
        monkeypatch.setattr(guard_module, "_pr_review_bodies", lambda *a, **k: ([], True))
        human = {
            "id": 1,
            "login": "a-human-collaborator",
            "type": "User",
            "body": "This drops the lock before the write.",
            "path": "src/benign.py",
        }
        out: list[dict] = []
        with _mock_inline(guard_module, [human]):
            blocked, _ = guard_module._check_inline_review_findings("5", uncounted_out=out)
        assert blocked is False, "a human comment must never BLOCK — awareness, not adjudication"
        assert out[0]["approx"]["unrecognised_reviewer"] == 1, out[0]
        assert "a-human-collaborator" in capsys.readouterr().err

    def test_a_strangers_P1_badge_is_SEEN_but_never_BELIEVED(self, guard_module, monkeypatch):
        """THE NEAR-MISS, pinned. Widening WHO IS SEEN must not widen WHO IS BELIEVED.

        `_INLINE_P1_RE` matches the BODY, not the author. So the first version of
        the author-filter widening let ANY GitHub account block a merge by posting
        an inline comment carrying a P1 badge — the authority hole
        `_MAINTAINER_ASSOCIATIONS` closes on the REPLY side, reproduced on the
        FINDING side. It was caught by an existing lock, not by review.

        Both halves are asserted together because either alone is satisfiable by
        the wrong fix: "does not block" passes if the comment is dropped entirely
        (the silent drop we just removed), and "is surfaced" passes while it also
        scores. The property is SEEN AND NOT SCORED.
        """
        monkeypatch.setattr(guard_module, "_pr_review_bodies", lambda *a, **k: ([], True))
        impostor = {
            "id": 9,
            "login": "some-passer-by",
            "type": "User",
            "body": "![P1 Badge](https://img.shields.io/badge/P1-red) This must block.",
            "path": "src/benign.py",
        }
        out: list[dict] = []
        with _mock_inline(guard_module, [impostor]):
            blocked, _ = guard_module._check_inline_review_findings("5", uncounted_out=out)
        assert blocked is False, "a stranger's P1 badge BLOCKED the merge — authority hole"
        assert out[0]["exact"]["doc_path"] == 0 and out[0]["exact"]["off_diff"] == 0, out[0]
        assert out[0]["approx"]["unrecognised_reviewer"] == 1, (
            f"seen-but-not-scored means it still reaches the row: {out[0]}"
        )

    def test_a_reviewer_already_answered_in_thread_stops_re_surfacing(
        self, guard_module, monkeypatch
    ):
        """Widening the author filter made engagement load-bearing HERE too.

        Without this, a comment a maintainer has already answered re-surfaces on
        every run forever — and a growing list of settled items is exactly how a
        genuinely unresolved one gets buried, which is the failure this whole
        branch exists to prevent. Same rule as the CodeRabbit path, same terms.
        """
        monkeypatch.setattr(guard_module, "_pr_review_bodies", lambda *a, **k: ([], True))
        comment = {
            "id": 77,
            "login": "a-human-collaborator",
            "type": "User",
            "body": "Consider a lock here.",
            "path": "src/benign.py",
        }
        reply = {
            "id": 78,
            "login": "WingedGuardian",
            "type": "User",
            "body": "Verified — not reachable, see the docstring.",
            "path": "src/benign.py",
            "reply_to": 77,
            # `assoc`, NOT `author_association` — the jq projection renames it,
            # and the first version of this test used the API's spelling. It then
            # failed for the right reason, which is the only way that bug is
            # visible: a fixture feeding a key the real producer never emits
            # builds no engagement at all, and the assertion would have "passed"
            # against a broken check had it been written the other way round.
            "assoc": "OWNER",
        }
        out: list[dict] = []
        with _mock_inline(guard_module, [comment, reply]):
            guard_module._check_inline_review_findings("5", uncounted_out=out)
        assert out[0]["approx"]["unrecognised_reviewer"] == 0, (
            f"an answered comment kept re-surfacing: {out[0]}"
        )

    def test_an_unknown_reviewers_review_BODY_is_counted_and_named(
        self, guard_module, monkeypatch, capsys
    ):
        """Codex round-1 P2 #2, VERIFIED at git_push_guard.py:3044 before acting.

        The review-body loop skipped every non-CodeRabbit author with a bare
        `continue`, so a reviewer delivering findings in a review BODY produced an
        ALL-ZERO record and the row fell back to the bare `ok` — this change's own
        blind spot, in the change built to remove it.
        """
        monkeypatch.setattr(
            guard_module,
            "_pr_review_bodies",
            lambda *a, **k: (
                [{"login": "some-other-reviewer[bot]", "body": "I found a race.", "state": ""}],
                True,
            ),
        )
        out: list[dict] = []
        with _mock_inline(guard_module, []):
            guard_module._check_inline_review_findings("5", uncounted_out=out)
        assert out[0]["approx"]["unclassified_review_bodies"] == 1, out[0]
        clause = guard_module._uncounted_clause(out)
        assert clause != "", "an unknown reviewer's body still rendered a bare `ok`"
        assert "some-other-reviewer[bot]" in capsys.readouterr().err

    def test_a_wrapper_review_body_does_not_fire_the_bucket(self, guard_module, monkeypatch):
        """THE MEASUREMENT, as a lock — and this test replaces one that pinned a bug.

        MEASURED 2026-09-20 over 21 live review bodies on 6 PRs: one reviewer
        posts a byte-identical 621-byte template on 6 of 6, carrying no findings
        (its findings go inline — PR #2194 had findings in BOTH rounds and its
        body was 621 bytes both times). Another reviewer's bodies vary 432-690
        bytes and carry real findings.

        A revision that keyed on AUTHORSHIP instead of CONTENT made this tail
        fire on 6 of 6 PRs. Two consequences, and the second is the worse: a
        signal that is always on is a signal nobody reads, AND it pinned
        `approx >= 1`, so the exact/approx split could never render an exact
        count on this repo — the round-1 fix, silently disabled by the round-2
        one. The test that had carried this measurement was deleted in that
        revision and replaced with a fixture body the real reviewer has never
        emitted, so the suite LOCKED the regression.

        The body below is the real template, not an invention. That is the whole
        point: a fixture nobody measured is how this went wrong.
        """
        monkeypatch.setattr(
            guard_module,
            "_pr_review_bodies",
            lambda *a, **k: (
                [
                    {
                        "login": "chatgpt-codex-connector[bot]",
                        "body": (
                            "\n### 💡 Codex Review\n\nHere are some automated review "
                            "suggestions for this pull request.\n\n**Reviewed commit:** "
                            "`6ab969b1dd`\n    \n\n<details> <summary>ℹ️ About Codex in "
                            "GitHub</summary>\n<br/>\n\nIf Codex has suggestions, it will "
                            "comment; otherwise it will react with 👍.\n</details>\n"
                        ),
                        "state": "",
                    }
                ],
                True,
            ),
        )
        out: list[dict] = []
        with _mock_inline(guard_module, []):
            guard_module._check_inline_review_findings("5", uncounted_out=out)
        assert out[0]["approx"]["unclassified_review_bodies"] == 0, out[0]
        assert guard_module._uncounted_clause(out) == "", (
            "the tail fired on a template body — it will now fire on every PR, and "
            "an always-on signal also pins approx>=1, killing the exact count"
        )

    #: The live template, captured not invented — see the fixture note below.
    _WRAPPER_BODY = (
        "\n### 💡 Codex Review\n\nHere are some automated review suggestions for "
        "this pull request.\n\n**Reviewed commit:** `6ab969b1dd`\n    \n\n"
        "<details> <summary>ℹ️ About Codex in GitHub</summary>\n<br/>\n\n"
        "If Codex has suggestions, it will comment; otherwise it will react "
        "with 👍.\n</details>\n"
    )

    def test_a_wrapper_with_content_APPENDED_is_not_suppressed(self, guard_module):
        """Codex P2 — a marker denylist silenced the shape most likely to matter.

        The predicate used to ask "does this body contain the template's two
        marker phrases?", which is TRUE of a body that opens with the template
        and then appends a real finding. That re-created the review-body blind
        spot for exactly the case worth catching, inside the noise-control fix.

        It is SUBTRACTIVE now: remove the template, ask what survives. A pure
        wrapper leaves nothing; a wrapper plus a summary leaves the summary.
        """
        assert guard_module._is_wrapper_review_body(self._WRAPPER_BODY) is True
        with_finding = (
            self._WRAPPER_BODY
            + "\n\n**Summary:** this drops the lock before the write and "
            "deadlocks under concurrency.\n"
        )
        assert guard_module._is_wrapper_review_body(with_finding) is False, (
            "a template with a finding appended was suppressed — the exact blind "
            "spot this bucket exists to close"
        )

    def test_a_reviewer_QUOTING_the_template_is_not_suppressed(self, guard_module):
        """The other half, and the marker approach failed it too.

        A human reporting "the Codex Review bot keeps saying 'automated review
        suggestions for this pull request' but misses a real NPE" contains both
        marker phrases and none of the template's structure. Suppressing that is
        a silent drop wearing the noise-control fix's clothes.
        """
        quoted = (
            "I think the Codex Review bot is broken — it keeps saying 'automated "
            "review suggestions for this pull request' but there is a real NPE at "
            "line 40 that it misses every single time."
        )
        assert guard_module._is_wrapper_review_body(quoted) is False, quoted

    def test_a_SHORT_real_body_is_never_mistaken_for_a_template(self, guard_module):
        """A defect in the fix above, caught by a sibling test rather than review.

        The subtractive predicate strips the template and asks whether the
        residue is trivial. On its own that ALSO suppresses any brief real body
        — "first pass: found a race." reduces to 19 characters of content, under
        the residue bound — so a reviewer who writes tersely was silently
        dropped. That is the same silent drop this bucket exists to close,
        reintroduced by its own noise control.

        The residue test is now gated on the template's SIGNATURE being present,
        so a body that is not this template is never measured against a
        template's bound, however short it is.
        """
        for terse in (
            "first pass: found a race.",
            "LGTM",
            "nit: typo",
            "I found a race.",
            "",
        ):
            assert guard_module._is_wrapper_review_body(terse) is False, (
                f"a short body was suppressed as a template: {terse!r}"
            )

    def test_the_bucket_counts_REVIEWS_not_reviewers(self, guard_module, monkeypatch):
        """Codex P2, and it was LIVE rather than latent.

        `unclassified_reviews` deduped on login while the NOTE reported its
        length as a number of `review(s)`. MEASURED on PR #2191: one author
        posted FOUR distinct bodies — potentially four different findings —
        which the deduped list announced as "1 review", understating by 4x.

        Re-reviews after a push are routine, so this is the common case, not an
        edge one. The count and the unit must describe the same thing.
        """
        monkeypatch.setattr(
            guard_module,
            "_pr_review_bodies",
            lambda *a, **k: (
                [
                    {"login": "a-bot[bot]", "body": "first pass: found a race.", "state": ""},
                    {"login": "a-bot[bot]", "body": "second pass: still racy.", "state": ""},
                    {"login": "a-bot[bot]", "body": "third pass: also a leak.", "state": ""},
                    {"login": "someone-else", "body": "unrelated concern.", "state": ""},
                ],
                True,
            ),
        )
        out: list[dict] = []
        with _mock_inline(guard_module, []):
            guard_module._check_inline_review_findings("5", uncounted_out=out)
        assert out[0]["approx"]["unclassified_review_bodies"] == 4, (
            f"four bodies were counted as fewer — the login dedup is back: {out[0]}"
        )

    def test_a_title_leading_with_an_html_comment_renders_its_prose(self, guard_module):
        """The reviewer whose findings most need surfacing led with machine noise.

        MEASURED on live comments: one review bot opens every inline comment
        with an HTML metadata comment, so the surfaced "title" was a truncated
        JSON blob — the reviewer was named and the finding was unreadable, which
        defeats the point of surfacing it at all.

        Both halves are asserted, because fixing only the strip leaves the title
        EMPTY: once the comment is gone, line 0 is blank and the prose sits
        below it. That is exactly what the first attempt at this fix produced.
        """
        body = (
            '<!-- devin-review-comment {"id": "BUG_pr-review-job-abc_0001", '
            '"file_path": "scripts/hooks/git_push_guard.py"} -->\n'
            "\n"
            "🟡 **Non-API commands trigger close advisories**\n"
            "\nMore detail here.\n"
        )
        title = guard_module._inline_title(body)
        assert "devin-review-comment" not in title, f"HTML comment reached the row: {title!r}"
        assert "file_path" not in title, f"machine metadata reached the row: {title!r}"
        assert title.strip(), "the title rendered EMPTY once the comment was stripped"
        assert "Non-API commands trigger close advisories" in title, title

    def test_a_body_less_approval_does_not_fire_the_bucket(self, guard_module, monkeypatch):
        """THE NEGATIVE CONTROL, and it is the half that keeps this useful.

        A row that annotates every PR teaches nobody to read it. The ONE shape
        that must not count is a body-less approval: it carries nothing for a
        session to be aware of.

        An earlier version of this test ALSO pinned a recognised reviewer's body
        as not counting, on the reasoning that another path handles it. That was
        wrong and the test was pinning the defect — see
        `test_a_recognised_reviewers_BODY_is_still_surfaced` below.
        """
        monkeypatch.setattr(
            guard_module,
            "_pr_review_bodies",
            lambda *a, **k: ([{"login": "a-human-collaborator", "body": "   ", "state": ""}], True),
        )
        out: list[dict] = []
        with _mock_inline(guard_module, []):
            guard_module._check_inline_review_findings("5", uncounted_out=out)
        assert out[0]["approx"]["unclassified_review_bodies"] == 0, out[0]
        assert guard_module._uncounted_clause(out) == "", (
            "a PR carrying only a bare approval must stay silent"
        )

    def test_a_recognised_reviewers_BODY_is_still_surfaced(self, guard_module, monkeypatch):
        """Codex P2, round 2 — and the finding was about MY round-1 fix.

        I excluded every recognised review login from this bucket, reasoning that
        another path already handles them. VERIFIED FALSE by reading all three
        readers: `_check_pr_review_findings` reads `issues/N/comments`, the inline
        scanner reads `pulls/N/comments`, and `_codex_reviews` reads a review's
        body only to tell a thread-reply wrapper from a review (#5069), never for
        findings. NOTHING in this file reads a Codex or Advanced-Security review
        body for FINDINGS.

        So the narrowing re-created a silent drop for the reviewers we trust
        MOST, inside the change written to remove silent drops. Being recognised
        earns a PARSING path for one's inline comments; it does not earn one's
        review BODY the right to go unmentioned.
        """
        monkeypatch.setattr(
            guard_module,
            "_pr_review_bodies",
            lambda *a, **k: (
                [
                    {
                        "login": "chatgpt-codex-connector[bot]",
                        "body": "A finding delivered in the body, not inline.",
                        "state": "",
                    }
                ],
                True,
            ),
        )
        out: list[dict] = []
        with _mock_inline(guard_module, []):
            guard_module._check_inline_review_findings("5", uncounted_out=out)
        assert out[0]["approx"]["unclassified_review_bodies"] == 1, (
            f"a recognised reviewer's BODY was silently dropped again: {out[0]}"
        )
        assert guard_module._uncounted_clause(out) != "", "the row still read a bare ok"

    def test_both_floor_causes_are_rendered_when_both_hold(self, guard_module):
        """Codex P2, round 2 — also about my round-1 fix, and worse in kind.

        The renderer returned on `approx` BEFORE testing `under_read`, so a
        simultaneously-true under-read cause was discarded — while the comment
        three lines above claimed the reason was "carried rather than collapsed".
        A comment asserting a property its own code lacks is the defect class
        this whole change exists to remove.

        The causes are INDEPENDENT and only one of them is recoverable by
        re-running, so a reader shown a single cause cannot tell whether retrying
        would recover the omitted reviews.
        """
        clause = guard_module._uncounted_clause(
            [
                {
                    "exact": {"doc_path": 1},
                    "approx": {"unrecognised_reviewer": 1},
                    "channel_under_read": 1,
                }
            ]
        )
        assert "could not be parsed" in clause, clause
        assert "under-reported" in clause, (
            f"the under-read cause was discarded when approx also held: {clause!r}"
        )
        assert "2+" in clause, clause

    def test_an_under_read_alone_keeps_the_unit_as_findings(self, guard_module):
        """The control for the unit rule above, and it is not symmetric.

        An under-read channel withholds findings it never handed over: that makes
        the total a FLOOR without making the things already counted stop being
        findings. Only `approx` changes the unit, so asserting the floor alone
        would not catch a renderer that hedged the unit on both causes.
        """
        clause = guard_module._uncounted_clause(
            [{"exact": {"doc_path": 2}, "approx": {}, "channel_under_read": 1}]
        )
        assert "2+ finding(s)" in clause, clause
        assert "item(s)" not in clause, f"an under-read alone must not hedge the unit: {clause!r}"

    # ---- the seam: real scan -> real row -------------------------------------

    def test_an_unrecognised_reviewers_finding_reaches_the_row(
        self, guard_module, monkeypatch, capsys
    ):
        """THE ACCEPTANCE BAR, replaying the live shape rather than a stylised one.

        PR #1705 carries 34 inline comments from a review bot this gate does not
        recognise (measured 2026-09-20, alongside 7 Codex and 5 CodeRabbit). Those
        land in `unmatched_bot`: read, surfaced to stderr, never scored. Before
        this change the row read a bare `ok` over all 34.
        """
        self._gates_clean_except_inline(guard_module, monkeypatch)
        comments = [
            {
                "id": 1,
                "reply_to": None,
                "login": "some-other-review-bot[bot]",
                "type": "Bot",
                "path": "src/benign.py",
                "body": "**A finding this gate cannot parse**\n\nDetails.",
            }
        ]
        with _mock_inline(guard_module, comments):
            rc = guard_module.check_pr_report("5")
        row = next(
            ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("inline-findings")
        )
        assert "NOT scored" in row, (
            f"an unrecognised reviewer's finding left the row saying only `ok`: {row!r}"
        )
        assert rc == 0, "surfacing an uncounted finding must not flip the verdict"

    def test_a_clean_pr_keeps_the_old_row(self, guard_module, monkeypatch, capsys):
        """Negative control, and it is load-bearing: a row that always carries a
        tail is a row nobody reads. Absence of noise is part of the contract."""
        self._gates_clean_except_inline(guard_module, monkeypatch)
        with _mock_inline(guard_module, []):
            rc = guard_module.check_pr_report("5")
        row = next(
            ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("inline-findings")
        )
        assert "NOT scored" not in row and "UNKNOWN" not in row, row
        assert rc == 0

    def test_the_verdict_does_not_move(self, guard_module, monkeypatch, capsys):
        """The constraint that keeps this a REPORTING change.

        Uncounted findings are uncounted by design. If surfacing them ever flips
        the report's verdict, the report and the enforcement arm disagree — which
        the characterization suite calls the one thing this report rests on not
        doing.

        A CONTROL, not a lock, and labelled as one deliberately. It passes against
        the pre-change module too, because it names no new symbol — so it cannot
        DETECT this change, only confirm the invariant survived it. "With and
        without the out-param" is not expressible: the report always passes it now.
        What it actually compares is the scan's own boolean against the report's
        return code, and the value is that a future edit which makes an uncounted
        finding block will fail here. Calling it a lock would overstate it, and an
        overstated test is one a later session trusts for the wrong reason.
        """
        self._gates_clean_except_inline(guard_module, monkeypatch)
        comments = [
            {
                "id": 1,
                "reply_to": None,
                "login": "some-other-review-bot[bot]",
                "type": "Bot",
                "path": "src/benign.py",
                "body": "**Unparseable**\n\nDetails.",
            }
        ]
        with _mock_inline(guard_module, comments):
            rc_report = guard_module.check_pr_report("5")
        capsys.readouterr()
        with _mock_inline(guard_module, comments):
            blocked, _ = guard_module._check_inline_review_findings("5")
        assert blocked is False, "the scan itself must still not block on an uncounted finding"
        assert rc_report == 0, "the row's tail must be informational, never a verdict"


def test_review_body_scan_blocks_when_the_reviewer_list_is_unimportable(
    guard_module, monkeypatch
):
    """Fix-audit B-1, the review-body channel: with no reviewer list the scan cannot
    tell a Codex verdict from anyone else's, so it blocks rather than walk to 'clean'."""
    import json as _json

    monkeypatch.setattr(guard_module, "_REVIEW_FINDINGS_ERROR", "review_findings is broken")
    body = {"login": "chatgpt-codex-connector[bot]", "type": "Bot", "body": "[P1] a real bug"}
    with patch.object(
        guard_module.subprocess,
        "run",
        return_value=subprocess.CompletedProcess([], 0, _json.dumps([body]), ""),
    ):
        block, msg = guard_module._check_pr_review_findings("1")
    assert block and "the hook tree is broken: review_findings is broken" in msg
