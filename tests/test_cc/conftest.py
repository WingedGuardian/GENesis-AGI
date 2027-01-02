"""Shared fixtures for CC invoker tests.

Two per-install paths are generated lazily on the launch path, and both are
redirected to temp for every test in this package so the suite never writes the
operator's real home:

* ``cc_span_settings_path`` → ``~/.genesis/cc-span-settings.json``, the settings
  file injected into dispatched sessions.
* ``_sealed_gh_config_dir`` → ``~/.genesis/gh-sealed``. Since 2026-09-25 it
  copies NO credential — but these tests still BUILD, WRITE and CHMOD that
  path, so without the redirect a run rewrites the real seal (contents replaced,
  locked at 0500) under the operator's home. Anything that builds an env for an
  invocation carrying ``bash_allowlist=("gh",)`` reaches it, which is a much
  wider set of tests than the ones that name the seal — MEASURED: before this
  fixture existed the allowlist launch tests created a real seal, and in the
  copying era it held the real token. Allowlist polarity on purpose: a test
  written next year inherits the isolation rather than having to remember it.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_oom_membership(tmp_path, monkeypatch):
    from genesis.cc import oom

    monkeypatch.setattr(oom, "_MEMBERSHIP", tmp_path / "absent-cgroup-membership")


@pytest.fixture(autouse=True)
def _isolate_pending_bookmark(tmp_path, monkeypatch):
    # Creating or reusing a foreground session drains pending bookmarks in the
    # background; a drain against the real file would claim and drop it.
    from genesis.cc.session_manager import SessionManager

    monkeypatch.setattr(SessionManager, "_PENDING_BOOKMARK_FILE", tmp_path / "pending_bookmark.json")


@pytest.fixture(autouse=True)
def _isolate_cc_span_settings(tmp_path, monkeypatch):
    from genesis.cc import invoker as inv_mod

    monkeypatch.setattr(
        inv_mod,
        "_CC_SPAN_SETTINGS_PATH",
        tmp_path / "cc-span-settings.json",
    )


@pytest.fixture(autouse=True)
def _isolate_sealed_gh_config(tmp_path, monkeypatch):
    from genesis.cc import invoker as inv_mod

    monkeypatch.setattr(
        inv_mod,
        "_SEALED_GH_CONFIG_DIR",
        tmp_path / "gh-sealed",
    )


@pytest.fixture(autouse=True)
def _guard_the_seal_isolation(tmp_path):
    """Fail loudly if the isolation above is ever removed.

    THE ORIGINAL RATIONALE IS NOW HISTORICAL, and saying so is the point: the
    seal no longer copies a credential, so deleting ``_isolate_sealed_gh_config``
    can no longer put the operator's token in a developer's home. Kept anyway,
    for a smaller reason that is still live — these tests build and CHMOD the
    directory named by ``_SEALED_GH_CONFIG_DIR``, so without the redirect a run
    rewrites the real seal (0500, contents replaced) underneath any dispatch
    using it, and one test deliberately drives that path to failure.

    Left in place rather than deleted because the cost is one assertion and the
    failure it prevents is silent either way. What was updated is the REASON: a
    fixture whose docstring cites a hazard that no longer exists teaches the next
    reader something false, and is the first thing deleted by someone who checks.
    """
    yield
    from genesis.cc import invoker as inv_mod

    sealed = inv_mod._SEALED_GH_CONFIG_DIR
    assert tmp_path in sealed.parents or sealed == tmp_path / "gh-sealed", (
        f"the gh seal is not redirected to tmp ({sealed}); a test in this "
        "package can write the operator's real credential into their home"
    )


@pytest.fixture(autouse=True)
def _no_real_oom_score_adj(monkeypatch):
    """The launch path raises the child's ``/proc/<pid>/oom_score_adj`` to 500.

    Raising needs no privilege, and these tests hand it fixed fake pids (4242,
    99999, 424201): on a live machine any process of the operator's that holds
    one of those pids would become the kernel's preferred OOM victim. Nothing
    here asserts the real write, so every test in the package gets a no-op.
    """
    from genesis.cc import invoker as inv_mod

    monkeypatch.setattr(inv_mod, "set_oom_score_adj", lambda *_a, **_k: None)


# ── Safety: prevent tests from signalling real process groups via killpg ────
# The issue: unpatched os.killpg in mock subprocess tests can send SIGKILL to
# every process the user owns (killpg(1, sig) == kill(-1, sig)).  Stub it so
# process_group_alive() always reads "not alive" and kill_process_group never
# reaches the real syscall.  Tests that genuinely need the real call can opt out
# with the real_killpg marker.
def _killpg_stub(*_a, **_k):
    raise ProcessLookupError  # report "not alive"; never reach the real syscall

@pytest.fixture(autouse=True)
def _killpg_stub_for_tests(request, monkeypatch):
    # Real-child lifecycle tests (test_resume_marker_job.py, test_managed_session.py, test_integration.py) opt in with @pytest.mark.real_killpg.
    if request.node.get_closest_marker("real_killpg") is None:
        monkeypatch.setattr("genesis.util.proc_kill.os.killpg", _killpg_stub)
    yield


@pytest.fixture(autouse=True)
def _no_real_claude_login(tmp_path, monkeypatch):
    """The launch path reads the login's expiry from ``~/.claude/.credentials.json``.

    Against the operator's real file, a test's path depends on whether their
    login is near expiry (a dead login turns on the API-key fallback); CI has no
    file at all. The real-home fallback becomes a file that does not exist; a
    test that sets ``CLAUDE_CONFIG_DIR`` (or patches ``credentials_path``) still
    gets its own.
    """
    import os
    from pathlib import Path

    from genesis.cc import login_health

    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    absent = tmp_path / "no-claude-home" / ".claude"

    def credentials_path() -> Path:
        base = os.environ.get("CLAUDE_CONFIG_DIR", "")
        return (Path(base).expanduser() if base else absent) / ".credentials.json"

    monkeypatch.setattr(login_health, "credentials_path", credentials_path)
