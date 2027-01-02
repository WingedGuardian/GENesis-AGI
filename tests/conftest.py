"""Shared test fixtures for Genesis v3."""

# ── sys.path guard: tests must import from THIS worktree, not from main ──
# The venv has an editable install (``pip install -e .``) whose ``.pth``
# file adds ``/home/ubuntu/genesis/src`` — the MAIN worktree's src — to
# ``sys.path`` at interpreter startup. Without this guard, running
# ``pytest`` from a sibling worktree collects tests from the worktree's
# ``tests/`` directory but imports ``genesis.*`` from main's source tree.
# The tests silently lie: they report PASS/FAIL against the wrong code.
#
# This block inserts the current worktree's own ``src`` at ``sys.path``
# position 0 before any test collects. pytest loads conftest.py during
# the collection phase, before any test module runs, and before the
# fixtures below import ``genesis.*``. Position 0 beats the editable
# install's path.
#
# Safety:
# - In the main worktree ``_WORKTREE_SRC`` resolves to the same directory
#   as the editable install's ``.pth``-injected path. The guard removes
#   and re-inserts that path at position 0 — a reorder, not a true no-op,
#   but semantically equivalent because only one ``genesis/`` package
#   exists on ``sys.path``. Import resolution is unchanged.
# - In a sibling worktree it shadows the editable install so tests resolve
#   against the worktree's source tree, which is what every test author
#   expects.
# - This is the structural fix for the 2026-04-10 worktree-test-isolation
#   footgun: before this guard, every sibling-worktree test run needed an
#   explicit ``PYTHONPATH=src`` prefix or it silently tested main instead.
import sys
from pathlib import Path

_WORKTREE_SRC = Path(__file__).resolve().parent.parent / "src"
if _WORKTREE_SRC.is_dir():
    _src_str = str(_WORKTREE_SRC)
    if _src_str in sys.path:
        # Already present but may not be at position 0 — move it to the
        # front so it shadows anything the editable install injected.
        sys.path.remove(_src_str)
    sys.path.insert(0, _src_str)

import contextlib  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402

# Before child conftests can resolve Hypothesis storage. Keep examples and
# constants between runs, inside the existing test-owned cache directory.
# Explicit caller/CI storage (including an empty value) retains precedence.
os.environ.setdefault(
    "HYPOTHESIS_STORAGE_DIRECTORY",
    str(_WORKTREE_SRC.parent / ".pytest_cache" / "hypothesis"),
)

import aiosqlite  # noqa: E402
import pytest  # noqa: E402


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup():
    """Complete an already-loaded dashboard before any subtree's fixtures run.

    Route-only imports leave api's page route unbound; Flask rejects its late
    decorator after registration. Pure tests must not import the dashboard's
    dependency/logging closure just to participate in this safety net.
    """
    if "genesis.dashboard._blueprint" in sys.modules:
        import genesis.dashboard.api  # noqa: F401 — canonical route registration

# ── Safety: prevent os.killpg(1, ...) from killing all processes ─────────
_real_killpg = os.killpg


def _safe_killpg(pgid: int, sig: int) -> None:
    """Safety wrapper that blocks os.killpg with pgid <= 1."""
    if pgid <= 1:
        raise ValueError(
            f"BLOCKED: os.killpg({pgid}, {sig}) would kill all user processes. "
            "Always set mock_proc.pid to an explicit value > 1 in tests."
        )
    _real_killpg(pgid, sig)


os.killpg = _safe_killpg  # type: ignore[assignment]


# ── Redirect pytest's temp tree onto disk, off every policed temp dir ─────
# pytest's ``tmp_path``/basetemp default under ``$TMPDIR``, and both places that
# resolves to here are small: a CC session's ``~/.genesis/cc-tmp`` (set by
# scripts/cc-slot.sh, budget-policed by ``genesis-tmp-watchgod``), and — with
# ``TMPDIR`` unset or ``/tmp`` — a 512 MB tmpfs, i.e. RAM. Left alone, a broad
# suite dumps hundreds of MB into one of them and pages the operator (MEASURED
# 2026-09-24: 255 MB of basetemp in the 512 MB RAM disk).
# This steers pytest's own basetemp to ``~/tmp`` (``big_tmp_dir``) instead —
# WITHOUT touching the process ``TMPDIR`` (which would desync CC's
# TMPDIR/CLAUDE_CODE_TMPDIR). Runs at config time, before any ``tmp_path``
# fixture resolves. Redirects by DEFAULT; no-ops on CI and when ``--basetemp``
# is passed. See ``genesis.util.tmp.should_redirect_pytest_basetemp``.
def _warn_without_escalating(message: str) -> None:
    """Emit a RuntimeWarning that CANNOT be turned into an exception.

    Every call site runs inside ``pytest_configure`` or ``pytest_unconfigure``
    (directly, or through ``_force_rmtree``). In configure any escaping
    exception is an INTERNALERROR that kills collection for the entire
    repository — and because the crash happens before the cleanup completes,
    the next run hits it again. That failure has now been reached twice by two
    different exception types (a ``TypeError`` from an ``onexc`` handler, then
    this), so the fix is the BOUNDARY rather than another predicate.

    ``RuntimeWarning`` is an ``Exception``, not an ``OSError``, so the
    ``except OSError`` around the caller does not stop it. MEASURED: under
    ``PYTHONWARNINGS=error`` (and ``python -W error``) a real pytest run dies
    with ``INTERNALERROR ... RuntimeWarning``. Note ``pytest -W error`` does
    NOT do this — pytest applies its own ``-W`` inside a ``catch_warnings``
    block, later than configure time — which is exactly why the interpreter-level
    form is easy to miss, and why the person most likely to have it exported is
    the one debugging this very warning.

    ``simplefilter("always")`` inside ``catch_warnings`` restores the global
    filter state on exit, so this neither leaks a filter nor suppresses anyone
    else's.
    """
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("always")
        warnings.warn(message, RuntimeWarning, stacklevel=3)


#: The kernel mount table `_force_rmtree` checks; a module attribute so a test
#: can point it at a synthetic table (a real bind mount needs privileges).
_MOUNTINFO = Path("/proc/self/mountinfo")


def _force_rmtree(path: str) -> None:
    """Remove a tree even when it contains unreadable or unwritable directories.

    ``shutil.rmtree(..., ignore_errors=True)`` CANNOT do this, and that is not a
    corner case here. Unlinking a file needs write+execute on its PARENT
    directory, so a single ``0o500`` dir strands the whole subtree — and
    ``ignore_errors`` discards the PermissionError without a trace, so the
    failure is perfectly silent.

    MEASURED 2026-09-25 on this install before the fix: ``~/tmp/pytest`` held 55
    leaves, all 55 with dead PIDs (so the reaper considered every one of them
    eligible) and all 55 containing an unwritable directory. Nothing had ever
    removed a single one of them. The producer is ordinary rather than exotic:
    ``tests/test_cc/conftest.py`` has an AUTOUSE fixture whose sealed gh config
    the code under test chmods read-only, and this suite chmods ``0o000`` at
    more than twenty sites. Those restore in a ``finally:`` — which is exactly
    what does not run on the SIGKILL this reaper exists for.

    WHY A PRE-PASS RATHER THAN A RETRY HANDLER, which is the whole design and
    was got wrong once. The obvious shape is an ``onexc`` handler that chmods
    and calls ``func(path)`` again. It does not work, for two independent
    reasons, both read from CPython 3.12's ``shutil`` rather than assumed:

    * ``onexc`` is invoked with the function that failed, and that is NOT always
      a one-path call. ``shutil.py:682`` and ``:781`` pass ``os.open`` (which
      needs ``(path, flags)``) and ``:692/:712/:808`` pass ``os.close`` (which
      needs a descriptor). Calling either with a single path raises
      ``TypeError`` — which is not an ``OSError``, so it escapes every
      ``except OSError`` around it, propagates out of ``pytest_configure``, and
      turns every run in the repository into an ``INTERNALERROR``. pytest's own
      handler guards exactly this with an allowlist
      (``_pytest/pathlib.py:101``: ``if func not in (os.rmdir, os.remove,
      os.unlink)``), which a reimplementation is very likely to drop, because
      the allowlist looks like defensive noise rather than the load-bearing line.
    * Even with the allowlist, retrying cannot fix an unreadable directory.
      After ``onexc(os.open, ...)`` at ``:682``, ``_rmtree_safe_fd`` falls past
      the ``else:`` and never descends — so the subtree is orphaned whatever the
      handler did. pytest's own ``rm_rf`` cannot remove a ``0o000`` directory
      either; it emits ``PytestWarning: (rm_rf) error removing ...`` and leaves
      it. Only granting the permission BEFORE the walk reaches the directory
      works.

    So: attempt the cheap removal first, and only if something survives, walk
    the tree top-down granting ``u+rwx`` on each directory before ``os.walk``
    descends into it, then remove again. ``topdown=True`` is what makes that
    possible — the descent into ``dirnames`` happens after the loop body, so
    chmod-ing them in the body is in time.

    No ``onexc`` handler ever calls ``func``, so the ``TypeError`` class above
    cannot recur. Nothing outside ``path`` is ever chmod-ed. Symlinks are never
    followed (``followlinks=False``, and directory symlinks are skipped
    explicitly) so a link inside the tree cannot be used to relax permissions on
    a target outside it, and a hardlink's shared inode is never touched because
    only DIRECTORIES are chmod-ed.

    Best-effort, and LOUD when it fails: anything still present after both
    passes is warned about rather than left silent, because a silently leaked
    leaf is the exact defect this replaced.

    LINUX-ONLY by design: the mount guard reads ``/proc/self/mountinfo`` and
    fails closed, so on a platform without it every directory is refused (with
    a warning) and per-run leaves accumulate. Genesis and its CI run on Linux.
    """
    import shutil
    import stat

    def _swallow(func, failed_path, exc):
        # Deliberately does NOTHING — in particular it never calls `func`. See
        # the docstring: `func` may be `os.open`/`os.close`, whose signatures a
        # single-path call does not satisfy, and the resulting TypeError is not
        # an OSError and would escape pytest_configure.
        return

    # A SYMLINK AS THE ROOT defeats both guards below, so it is handled before
    # them. `os.chmod` follows links, and `os.walk` follows its TOP regardless of
    # `followlinks` (os.py:344 vs :401) — so a leaf that is a link would relax
    # permissions on, and walk into, a tree outside this one. The reaper selects
    # leaves by NAME (an all-digits dead pid) and never checks the type, so this
    # is reachable rather than theoretical. Unlink the link; never its target.
    if os.path.islink(path):
        with contextlib.suppress(OSError):
            os.unlink(path)
        # A failed unlink (an unwritable parent) must not read as success: the
        # same warning the directory path gives, never an exception.
        if os.path.lexists(path):
            _warn_without_escalating(
                f"genesis: could not remove the stale pytest temp link at {path}; "
                "its parent is not writable by this user. It will be retried on "
                "the next run."
            )
        return

    # A NON-DIRECTORY ROOT (a regular file, or a hard link to one) is unlinked
    # and nothing more. The permission pass below chmods what it walks, and for
    # a hard link that would change a shared inode outside this tree.
    try:
        root_mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    except OSError as exc:
        # e.g. EACCES on a parent that is readable but not searchable: the leaf
        # is there but cannot be inspected, which must not read as a removal.
        _warn_without_escalating(
            f"genesis: cannot inspect the pytest temp at {path} ({exc}); not removed. "
            "It will be retried on the next run."
        )
        return
    if not stat.S_ISDIR(root_mode):
        with contextlib.suppress(OSError):
            os.unlink(path)
        if os.path.lexists(path):
            _warn_without_escalating(
                f"genesis: could not remove the stale pytest temp entry at {path}; "
                "its parent is not writable by this user. It will be retried on "
                "the next run."
            )
        return

    # A MOUNT POINT AT OR BELOW THE ROOT is refused, never removed through.
    # `followlinks=False` governs symlinks only: os.walk and shutil.rmtree both
    # cross a bind mount, so a mount left under a crashed run's basetemp would
    # have its SOURCE erased. scripts/disk_reclaim.py already guards its own
    # rmtree targets this way; the same helpers are reused rather than copied.
    # An unreadable mount table refuses too (fail closed), as there.
    reclaim = private_module(
        "_genesis_disk_reclaim_for_conftest",
        Path(__file__).resolve().parent.parent / "scripts" / "disk_reclaim.py",
    )
    mounts = reclaim._mount_points(_MOUNTINFO)
    mount = None if mounts is None else reclaim._mount_at_or_below(Path(path).resolve(), mounts)
    if mounts is None or mount is not None:
        reason = (
            "the mount table is unreadable"
            if mounts is None
            else f"{mount} is mounted at or below it"
        )
        _warn_without_escalating(
            f"genesis: refusing to remove the pytest temp tree at {path}: {reason}. "
            "Unmount it, then it will be retried on the next run."
        )
        return

    shutil.rmtree(path, onexc=_swallow)
    # lexists, not exists: `exists` follows symlinks and reports False for a
    # DANGLING one, so a leaf left behind as a broken link would read as a clean
    # removal. Belt-and-braces rather than load-bearing, and labelled as such
    # because the distinction is invisible: the symlink-root guard above already
    # handles every dangling leaf this function is actually given, so the only
    # way here is a TOCTOU (a directory swapped for a broken link between that
    # check and this one). No test binds it — MEASURED: reverting to `exists`
    # leaves the suite green — and it is kept because it is free and correct,
    # not because anything proves it necessary.
    if not os.path.lexists(path):
        return

    # Something survived — grant traversal+write top-down, then try once more.
    def _grant(target: str) -> None:
        # Suppressed, not ignored: a directory we cannot chmod is reported by the
        # warning at the end rather than raised out of pytest_configure.
        with contextlib.suppress(OSError):
            os.chmod(target, os.stat(target).st_mode | stat.S_IRWXU)

    # Re-check the root right before the permission pass: `_grant` and `os.walk`
    # both follow a symlink at the top, so a root swapped for a link since the
    # first check would relax permissions outside the tree. This narrows that
    # window to microseconds; only a same-uid writer could use it at all.
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            _warn_without_escalating(
                f"genesis: the pytest temp at {path} stopped being a directory "
                "during cleanup; left as is."
            )
            return
    except FileNotFoundError:
        return
    except OSError:
        pass  # the final lexists check below reports anything left behind
    _grant(path)
    for dirpath, dirnames, _files in os.walk(path, topdown=True, followlinks=False):
        for name in dirnames:
            child = os.path.join(dirpath, name)
            if os.path.islink(child):
                continue  # never chmod through a link — the target may be outside
            _grant(child)

    shutil.rmtree(path, onexc=_swallow)
    if os.path.lexists(path):
        _warn_without_escalating(
            f"genesis: could not fully remove the pytest temp tree at {path}; "
            "something under it is undeletable by this user. It will be retried "
            "on the next run."
        )


def _reap_stale_pytest_basetemps(pytest_base: str) -> None:
    """Remove per-PID basetemp dirs left by runs that exited abnormally (SIGKILL/
    host crash — ``pytest_unconfigure`` never ran). A leaf is stale iff its name
    is an integer PID that is no longer alive; LIVE PIDs (concurrent runs) are
    spared, so this never touches another in-flight suite. Best-effort — this is
    the safety net that makes cleanup survive abnormal exits (``pytest_unconfigure``
    handles the normal path)."""
    try:
        names = os.listdir(pytest_base)
    except OSError:
        return
    for name in names:
        # isdecimal (NOT isdigit): isdigit is True for superscripts like '²' whose
        # int() raises ValueError — this loop must never raise out of
        # pytest_configure (that would break collection for the WHOLE suite,
        # strictly worse than the leak it prevents).
        if not name.isdecimal():
            continue
        pid = int(name)
        if pid <= 1:
            continue  # our leaf is always our own PID (>1); never signal 0/1
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            # dead → reap. Isolated per leaf: one leaf that raises must not unwind
            # into pytest_configure's fallback, which abandons the redirect, and
            # it would do so on every run because the leaf is never removed.
            try:
                _force_rmtree(os.path.join(pytest_base, name))
            except Exception as exc:  # noqa: BLE001 — see above
                _warn_without_escalating(
                    f"genesis: could not reap the stale pytest temp {name} ({exc!r})."
                )
        except (OSError, OverflowError):
            # alive-but-not-ours (PermissionError), transient, or an out-of-PID-range
            # name (os.kill(10**30,0) → OverflowError, which is NOT an OSError) → spare.
            pass


def _is_introspection_only(config) -> bool:
    """Modes that print and exit without running tests (--help/--fixtures/--markers).

    Kept as a predicate rather than inlined so the exemption set is one
    reviewable list; see the caller for why these must not be blocked.

    ``version`` is deliberately NOT in that list, which is not obvious. MEASURED
    across two pytest versions, because the project pins only ``pytest>=8.0`` and
    the behaviour differs between them:

    * ``--version`` — ``Config.main()`` short-circuits it (it matches the literal
      token at count 1) before the infrastructure starts, so we never run.
      Same on 9.0.3 and 9.1.1.
    * ``--version --version`` / ``-VV`` — ``helpconfig.pytest_cmdline_main``
      returns at ``version > 1``, before ``_do_configure()``. Again never run.
    * ``-V`` — VERSION-DEPENDENT, and that is the whole reason this note exists.
      On 9.0.3 neither branch fires (``Config.main`` matches the *string*
      ``--version``, and ``version == 1`` is not ``> 1``), so it falls through to
      ``wrap_session`` and runs the WHOLE SUITE. On 9.1.1 pytest answers it early
      and this hook never loads.

    Removing ``version`` is right under EITHER behaviour: where ``-V`` never
    reaches us the entry is simply dead, and where it does reach us it is a full
    unserialized suite that exempting would wave straight past the lock — the
    opposite of the point. It reads like a harmless entry, which is why the
    measurement is written down rather than left to the next reader's intuition,
    and why the test guarding it asserts the safety PROPERTY (``-V`` never runs a
    session past a held lock) rather than either version's mechanism. An earlier
    version of that test encoded 9.0.3's behaviour and failed on CI's 9.1.1.
    """
    opt = config.option
    return any(
        getattr(opt, name, False)
        for name in ("help", "showfixtures", "show_fixtures_per_test", "markers")
    )


pytest_plugins = [
    "tests._live_fence",
    "tests._live_closure",
    "tests._live_outbound",
    "tests._live_writes",
    "tests._litellm_isolation",
    "tests._rerun_ledger",
    "tests._session_config",
    "tests._shard_select",
]


@contextlib.contextmanager
def _placed_by_the_real_home():
    """HOME set back to what it was as the run started while the box lock and
    basetemp are placed, so both keep exactly the locations ``Path.home()`` gives
    them without the live closure's private test HOME; restored after.

    HOME as the run started, not the passwd entry: the two differ under
    ``sudo -E`` or an overridden HOME, and the lock and basetemp follow HOME. A
    run that started with HOME unset gets it unset again, so ``Path.home()``
    falls back to the passwd entry as it would have.

    Only CALL-time resolution may run inside. The modules the placement uses are
    imported before entering: ``genesis.util``'s package init imports
    ``process_lock``, which binds ``Path.home()`` at import, so importing it in
    here would bind the real home for the whole run.

    It undoes only the closure's own redirect: a HOME something else set (a test
    driving this hook with its own HOME) is left alone."""
    from tests import _live_closure

    before = _live_closure._S.home_before
    saved = os.environ.get("HOME")
    if _live_closure._S.home and saved == _live_closure._S.home:
        if before is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = before
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = saved


def pytest_configure(config):
    # Imported under the test HOME, never inside the real-home window below.
    import genesis.util.pytest_lock  # noqa: F401
    import genesis.util.tmp  # noqa: F401

    with _placed_by_the_real_home():
        _configure_lock_and_basetemp(config)
    # Armed AFTER the lock (a run refused by it exits above) and after basetemp is
    # placed (the fence allows fakes under it). See tests/_live_fence.py.
    from tests import _live_closure, _live_fence, _live_outbound, _live_writes

    _live_fence.install(config)
    # Live state paths and endpoints out of the environment, before any test runs
    # (a test's own monkeypatch still wins). See tests/_live_closure.py.
    _live_closure.install(config)
    # In-process connects to live services on this machine, refused as on CI
    # (reads the real home the live fence resolved). See tests/_live_outbound.py.
    _live_outbound.install(config)
    # Report direct in-process writes after the existing boundaries are armed.
    # Remains observational until #4193's accuracy and complete-census gates pass.
    _live_writes.install(config)


def _configure_lock_and_basetemp(config):
    # ── Box-wide serialization ─────────────────────────────────────────────
    # Acquire BEFORE anything else, and before the basetemp early-return
    # below, so every exit path from this function is already governed.
    #
    # This is the choke point every run of THIS repo's suite shares, whatever
    # launched it and from whichever worktree — nothing else sits on the path of
    # a cron job, a plain SSH shell or a background session. (The gauntlet
    # scores FOREIGN fixture projects with their own rootdir, so this conftest
    # never loads for it — it acquires the same lock itself.) Non-blocking and
    # fail-open by contract, so a fault here can never stop the suite from
    # running — see genesis.util.pytest_lock.
    from genesis.util import pytest_lock
    from genesis.util.tmp import big_tmp_dir, should_redirect_pytest_basetemp

    global _BOX_LOCK
    lock = pytest_lock.acquire()
    config._genesis_pytest_lock = lock
    _BOX_LOCK = lock
    if not config.pluginmanager.hasplugin("timeout"):
        # The holder record says so, which the stall report quotes: nothing
        # will end a hung test in this run.
        lock.note_suffix = "per-test timeout: none (pytest-timeout is not active)"
    if lock.blocked and not _is_introspection_only(config):
        pytest.exit(lock.message, returncode=pytest_lock.EXIT_LOCK_HELD)
    elif lock.blocked:
        # Introspection modes run _do_configure() OUTSIDE wrap_session, so an
        # Exit raised here escapes as a pluggy traceback (MEASURED: --help and
        # --markers exit 1 with a traceback; --fixtures discards the status and
        # exits 0, so a blocked call looks like it SUCCEEDED and listed
        # nothing). They also collect nothing and run no tests, so there is no
        # resource to govern — let them through.
        lock.release()

    # Decide FIRST (pure, no I/O) — only touch the filesystem when we actually
    # redirect, so the no-op / CI / explicit-`--basetemp` path never creates
    # `~/tmp` (which would break a read-only-home run during config).
    if not should_redirect_pytest_basetemp(
        current_basetemp=config.option.basetemp,
        ci_env=os.environ.get("CI"),
        tmpdir_env=os.environ.get("TMPDIR"),
    ):
        return
    # Scope the leaf per-process. pytest CLEARS an explicit basetemp at session
    # start and roots tmp_path directly under it (no pytest-of-<user> numbered
    # rotation), so two concurrent runs sharing one path would rmtree each other's
    # live temp. The box lock now serializes runs that load this conftest, but a
    # deliberate override (GENESIS_PYTEST_LOCK=0) or a foreign-rootdir run can
    # still overlap, so the per-pid leaf remains what keeps their temp isolated.
    #
    # FAIL OPEN on any filesystem error. The predicate above redirects by default
    # and exempts CI by reading `$CI`, so an unrecognised CI with a read-only
    # `$HOME` would reach this block — and an OSError escaping `pytest_configure`
    # kills collection for the WHOLE suite, which is strictly worse than the RAM
    # disk this redirect exists to protect. Falling back leaves pytest's own
    # default, i.e. exactly the behaviour that environment has today. This is what
    # makes CI detection an optimisation rather than a correctness requirement.
    # BROAD by design, and this is the second layer rather than the first. The
    # narrow `except OSError` below was correct for the filesystem calls it was
    # written for, and twice now something in this block has raised a class it
    # does not cover (a TypeError out of an onexc handler; a RuntimeWarning
    # escalated by an interpreter-level filter). Cleanup is best-effort by
    # contract, and an exception escaping pytest_configure kills collection for
    # the whole repository — so at THIS boundary, breadth is the safer error.
    # Each specific cause is still fixed at its source; this stops the next one
    # being catastrophic rather than cosmetic.
    try:
        pytest_base = os.path.join(big_tmp_dir(), "pytest")
        # Reap dead-PID leaves from prior abnormal exits BEFORE creating ours, so
        # the ~/tmp/pytest dir can't accumulate (the daily hygiene job only prunes
        # direct children of ~/tmp, whose mtime every run refreshes — so it never
        # ages out).
        _reap_stale_pytest_basetemps(pytest_base)
        target = os.path.join(pytest_base, str(os.getpid()))
        Path(target).mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001 — see the note above the try
        # Say so. A silent fall-back lands the temp tree back on whatever
        # pytest's default is — which on an install with a tmpfs /tmp is the
        # RAM disk this redirect exists to avoid. The operator's next signal
        # would otherwise be the incident recurring.
        _warn_without_escalating(
            f"genesis: could not place pytest basetemp on disk ({exc}); "
            "falling back to pytest's default, which may be a small tmpfs. "
            "Set GENESIS_BIG_TMP to a writable on-disk directory."
        )
        return
    config.option.basetemp = target
    config._genesis_basetemp_cleanup = target


def pytest_unconfigure(config):
    """Remove the per-process basetemp tree this session created. pytest wipes an
    explicit basetemp at session START but never at exit, and each run gets a new
    PID, so without this the ``~/tmp/pytest/<pid>`` dirs would accumulate (the
    daily hygiene job only prunes direct children of ``~/tmp``, whose mtime every
    new run refreshes — so it never ages out). Best-effort.

    Uses :func:`_force_rmtree`, not ``shutil.rmtree(ignore_errors=True)`` — see
    that function for why the plain form silently leaks every tree this suite
    produces."""
    target = getattr(config, "_genesis_basetemp_cleanup", None)
    try:
        from tests import _live_closure, _live_fence

        _live_fence.uninstall_files(config)
        _live_closure.uninstall_files(config)
        # The session's test HOME (tests/_live_closure.py), recorded on the config
        # the closure installed on: a test that drives this hook with its own
        # config never reaches the live one. Forced removal: tests leave
        # read-only trees (git objects) in it.
        home = getattr(config, "_genesis_live_home_cleanup", None)
        if home:
            try:
                _force_rmtree(home)
            except Exception as exc:  # noqa: BLE001 — best-effort, as below
                _warn_without_escalating(f"genesis: cleanup of the test HOME {home} failed ({exc!r}).")
        if target:
            # BROAD for the same reason as pytest_configure's fallback: a hook that
            # raises turns a passing suite into exit 1, and cleanup is best-effort.
            # MEASURED triggers: RecursionError from shutil's recursive removal on a
            # very deep tree; an AttributeError if disk_reclaim's helpers move.
            try:
                _force_rmtree(target)
            except Exception as exc:  # noqa: BLE001 — see above
                _warn_without_escalating(
                    f"genesis: pytest temp cleanup of {target} failed ({exc!r}); "
                    "it will be retried on the next run."
                )
    finally:
        # Release the box-wide lock LAST, so it spans the whole session including
        # this cleanup — but in a `finally`, so a cleanup that raises cannot leave
        # the lock held and block every other test run on the machine. (flock also
        # drops on process death, so a crash cannot wedge the box permanently;
        # this is the orderly path, not the only one.)
        lock = getattr(config, "_genesis_pytest_lock", None)
        if lock is not None:
            lock.release()


# ── Safety: prevent tests from polluting production circuit breaker state ──
@pytest.fixture(autouse=True)
def _isolate_circuit_breaker_state(tmp_path, monkeypatch):
    """Redirect circuit breaker state file to tmp_path for all tests."""
    import genesis.routing.circuit_breaker as cb_mod

    monkeypatch.setattr(cb_mod, "_STATE_FILE", tmp_path / "cb_state.json")


# ── Hermetic: the web fetch guard never resolves a name over the network ──
@pytest.fixture(autouse=True)
def _no_real_dns_in_fetch_guard(monkeypatch):
    """``genesis.web.egress`` resolves every fetch host before a backend runs.
    Tests use synthetic hosts (``hard.example``, ``down.example.com``) that must
    neither reach a real resolver nor depend on its answer, so every name
    resolves to nothing, which the guard does not refuse; IP literals are judged
    without resolving. Guard tests install their own resolver. The per-process
    trusted-network cache is cleared, and so is a trusted-network override the
    runner's environment carries. The shared ``monkeypatch`` (not a
    fixture-owned one) so a test's own patch of the same seam is undone in order."""
    from genesis.util import trusted_networks
    from genesis.web import egress

    async def no_answer(host, port):
        return []

    monkeypatch.setattr(egress, "_resolve", no_answer)
    # Trusted networks are read once per process; each test reads its own env.
    monkeypatch.setattr(egress, "_trusted", None)
    monkeypatch.delenv(trusted_networks.ENV_VAR, raising=False)


# ── The dashboard update routes: one sandbox for every test that imports them ──
@pytest.fixture
def updates_sandbox(tmp_path, monkeypatch):
    """HOME, GENESIS_HOME and every path constant of
    ``genesis.dashboard.routes.updates`` in a temporary home, its ``Popen``
    refusing, and a scratch git repository as ``_GENESIS_ROOT``. See
    tests/_update_routes_sandbox.py; tests/test_dashboard/
    test_update_sandbox_coverage.py requires it of every module importing the routes."""
    from tests._update_routes_sandbox import isolate_update_routes, scratch_repo

    return isolate_update_routes(
        monkeypatch, tmp_path / "sandbox-home", scratch_repo(tmp_path / "sandbox-repo")
    )


# ── The deploy engine probe: unanswered for tests that build a health snapshot ──
@pytest.fixture
def deploy_engine_unanswered(monkeypatch):
    """The health snapshot's deploy section runs ``scripts/deploy_candidates list
    --json`` against this checkout, which reads the install's real deploy manifest
    and which the live fence refuses. Tests that build a whole snapshot answer it
    the way an unreachable engine does (``None``: carried as unknown, never 0)."""
    import importlib

    # The package re-exports a function named deploy_health; patch the module.
    module = importlib.import_module("genesis.observability.snapshots.deploy_health")
    monkeypatch.setattr(module, "_observe_engine", lambda *args, **kwargs: None)


# ── Graph-traversal telemetry is OFF unless a test opts in ─────────────────
@pytest.fixture(autouse=True, scope="session")
def _graph_telemetry_off():
    """Most traversal tests build minimal databases with no ``eval_events``
    table, and several assert an exact count of WARNING records on the degraded
    path. A telemetry write there would fail and log, changing what those tests
    measure. Telemetry tests opt back in with
    ``monkeypatch.delenv("GENESIS_GRAPH_TELEMETRY_DISABLED")``.

    Session-scoped and without ``monkeypatch`` on purpose. pytest sets up
    same-scope autouse fixtures in NAME order, and this name sorts before
    ``_guard_db_crud_not_mocked``: requesting the shared ``monkeypatch`` here
    created it before the guard, so it was undone only AFTER the guard's check,
    and the guard reported the legitimate ``monkeypatch.setattr(obs_crud, ...)``
    patches in ``tests/test_awareness/`` as leaks (15 errors in
    ``test_cc_slot_alert.py`` alone, measured with ``--setup-show``)."""
    key = "GENESIS_GRAPH_TELEMETRY_DISABLED"
    prior = os.environ.get(key)
    os.environ[key] = "1"
    yield
    if prior is None:
        os.environ.pop(key, None)
    else:
        os.environ[key] = prior


# ── Safety: prevent tests from writing REAL durable alerts ──────────────────
@pytest.fixture(autouse=True)
def _isolate_alert_queue(tmp_path):
    """Redirect the durable alert-queue root to tmp for ALL tests.

    ``_alert_flap`` / ``_alert_starved`` (watchdog) and the alert-drain init
    resolve their queue root via ``env.alert_queue_root()``; patching that one
    resolver keeps any test reaching an alert path from writing a REAL
    ``~/.genesis/alerts/queue`` entry that the live server drains to the owner's
    Telegram (this happened — test-sized 'flap-damping' backoff values were
    delivered as real incidents). Surgical: only the alert-queue root, NOT
    ``GENESIS_HOME`` globally, so config/state reads are untouched. The HOST
    guardian queue (``config.state_path``) is a separate path, unaffected.

    Uses a fixture-OWNED ``MonkeyPatch`` (not the shared ``monkeypatch``
    fixture) so a test that calls ``monkeypatch.undo()`` mid-body cannot revert
    this suite-isolation patch and re-expose the real queue — mirrors
    ``_isolate_user_config_dir``.
    """
    mp = pytest.MonkeyPatch()
    mp.setattr(
        "genesis.env.alert_queue_root",
        lambda: tmp_path / "alerts" / "queue",
    )
    # The awareness tick also reads the root Tailscale watchdog's /run file and
    # asks systemd about its timer; a real event or a real timer on the test
    # machine must not become an observation.
    mp.setenv("GENESIS_TSWD_STATE_FILE", str(tmp_path / "no-tailscale-watchdog.json"))
    mp.setenv("GENESIS_TSWD_SYSTEMCTL", "/bin/false")
    # At >= 80% of the live PID budget the tick would also write a breakdown of
    # the real /proc into the real ~/.genesis/logs/pid_snapshots.
    mp.setenv("GENESIS_PID_BREAKDOWN_DISABLED", "1")
    # Every test that exhausts the DB lock retries would otherwise write a
    # lock-holder snapshot into the real ~/.genesis/logs/lock_snapshots.
    mp.setenv("GENESIS_LOCK_SNAPSHOT_DISABLED", "1")
    yield
    mp.undo()


# ── Determinism: a launcher's systemd-run option probe is not a process to count ─
@pytest.fixture(autouse=True)
def _no_systemd_run_option_probe():
    """``literal_scope_args`` asks ``systemd-run`` for every scope a launcher builds,
    which tests counting that launcher's processes would see, and it would make what
    they build depend on the machine. Answers as an older systemd would, so no option is
    added. Its own tests call the real function. Fixture-owned ``MonkeyPatch``, as above."""
    mp = pytest.MonkeyPatch()
    mp.setattr("genesis.util.systemd._systemd_run_refuses_literal_arguments", lambda: True)
    yield
    mp.undo()


# ── Hermetic: the headless_background lever and what it pins (#5948) ─────────
@pytest.fixture(autouse=True)
def _no_inherited_one_turn_env():
    """A session Genesis dispatches runs with the one-turn variables set
    (``genesis.cc.child_env``), and so does any test run it starts; a run started
    with ``GENESIS_HEADLESS_BACKGROUND`` set would choose the lever's mode for
    every test. Neither is the test's own input, so each test starts without
    them and sets what it needs. Fixture-owned ``MonkeyPatch``, as above."""
    from genesis.cc.child_env import SINGLE_TURN_ENV, UPDATE_SHELL_ENV
    from genesis.cc.headless_background_config import ENV_VAR

    mp = pytest.MonkeyPatch()
    for name in (ENV_VAR, *SINGLE_TURN_ENV, *UPDATE_SHELL_ENV):
        mp.delenv(name, raising=False)
    yield
    mp.undo()


# ── Safety: prevent tests from moving files into the REAL trash ─────────────
@pytest.fixture(autouse=True)
def _isolate_trash_root(tmp_path):
    """Point ``genesis.trash``'s home trash at tmp. A test's ``tmp_path`` sits on
    the same volume as ``~/.genesis``, so without this any code path that trashes
    (cognitive rollback, the task-worktree reset) would rename test files into
    the live ``~/.genesis/trash``. Fixture-owned ``MonkeyPatch``, as above."""
    mp = pytest.MonkeyPatch()
    mp.setattr("genesis.trash.home_trash_root", lambda: tmp_path / "genesis-trash")
    yield
    mp.undo()


# ── Hermetic: no test inherits another's shared-connection discard counts ──
@pytest.fixture(autouse=True)
def _fresh_discard_counts(monkeypatch):
    """The discard counter (``genesis.db.write_counts``) is process-wide, so a
    discard one test makes would otherwise be flushed by a later test's
    process-exit or shutdown flush, into that test's database. The kill switch
    is cleared too: a runner that exports it would turn every counting test off."""
    from genesis.db import write_counts

    monkeypatch.delenv("GENESIS_DB_WRITE_COUNTS_DISABLED", raising=False)
    write_counts._reset()
    yield
    write_counts._reset()


# ── Safety: prevent tests from creating the REAL content-boundary key ───────
@pytest.fixture(autouse=True)
def _isolate_boundary_key(tmp_path):
    """Point the sanitizer's per-install boundary key at tmp and drop the cached
    key, so no test creates or reads ``~/.genesis/boundary_key`` and each test
    starts from a known state. Fixture-owned ``MonkeyPatch``, as above."""
    import genesis.security.sanitizer as sanitizer

    mp = pytest.MonkeyPatch()
    mp.setattr("genesis.env.boundary_key_path", lambda: tmp_path / "boundary_key")
    mp.setattr(sanitizer, "_boundary_key", None)
    yield
    mp.undo()


# ── Safety: a ticking test must not start the REAL daily git fsck ──────────
@pytest.fixture(autouse=True)
def _skip_daily_git_deep_scan():
    """Mark the awareness loop's daily deep scan as just run, so a test that
    drives a real tick never launches `git fsck --full` over the real repo as a
    background task that outlives the test's event loop (and writes the real
    verdict file). Tests of the scan reset the guard themselves. Applied only
    when the module is already loaded: importing it here costs ~5 s per test
    process, and a test that imports it lazily runs the scan as it always did."""
    import time

    awareness_loop = sys.modules.get("genesis.awareness.loop")
    if awareness_loop is None:
        yield
        return
    mp = pytest.MonkeyPatch()
    mp.setattr(awareness_loop, "_last_git_deep_run_at", time.monotonic())
    mp.setattr(awareness_loop, "_git_deep_task", None)
    mp.setattr(awareness_loop, "_git_deep_stopped", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True)
def _reset_memory_alarm_breakdown():
    """Drop the memory alarm's held process breakdown (``errors._memory_culprits``)
    so one test firing the alarm cannot hand its line to the next. Applied only
    when the module is already loaded, like the deep-scan guard above."""
    errors = sys.modules.get("genesis.mcp.health.errors")
    if errors is None:
        yield
        return
    mp = pytest.MonkeyPatch()
    mp.setattr(errors, "_memory_culprits", None)
    # The codex_mcp_held alarm's scan reads the real /proc; tests that exercise
    # it install their own scan. Its 60 s cache and blind-log stamp reset too.
    # An empty Scan, as the real scan returns on a box with no app-server: a
    # complete reading that nothing is held (None is not a value scan returns).
    from genesis.sentinel.codex_mcp_stop import Scan as _EmptyScan

    mp.setattr(errors, "_codex_mcp_scan", _EmptyScan)
    mp.setattr(errors, "_codex_mcp_cache", None)
    mp.setattr(errors, "_codex_mcp_blind_logged_at", None)
    mp.setattr(errors, "_codex_mcp_refresh_lock", None)
    mp.setattr(errors, "_codex_mcp_row_unread_logged_at", None)
    # Same for the process_memory_high alarm: no real /proc scan by default.
    from genesis.sentinel.process_stop import Scan as _EmptyProcessScan

    mp.setattr(errors, "_process_scan", lambda threshold: _EmptyProcessScan(threshold_mb=threshold))
    mp.setattr(errors, "_process_cache", None)
    mp.setattr(errors, "_process_blind_logged_at", None)
    mp.setattr(errors, "_process_refresh_lock", None)
    yield
    mp.undo()


@pytest.fixture(autouse=True)
def _isolate_checkout_lock_path(tmp_path):
    mp = pytest.MonkeyPatch()
    mp.setattr(
        "genesis.cc.checkout_lock.checkout_lock_path",
        lambda: tmp_path / "genesis-checkout.lock",
    )
    yield
    mp.undo()


# ── Safety: prevent tests from writing REAL merge-override audit rows ───────
@pytest.fixture(autouse=True)
def _isolate_override_log(tmp_path):
    """Redirect the merge gate's override STORE to tmp for ALL tests.

    Any test that drives ``git_push_guard`` with an override sigil in the command
    now produces a durable audit row, and the default path is the live log the
    operator reads. MEASURED before this existed: four rows describing a PR that
    does not exist — one blocked command retried during development — reached the
    real store and had to be removed by hand. A store nobody isolated records
    fiction before it records anything true.

    Repo-wide rather than under ``tests/test_hooks/``: ``tests/test_scripts/``
    also drives these hooks (some as subprocesses), and a bare local
    ``git merge x  # merge-to-main-override`` is enough to write a row — no PR,
    no network. Set on the environment so subprocess-launched hooks inherit it.

    Uses a fixture-OWNED ``MonkeyPatch`` (not the shared ``monkeypatch``
    fixture) so a test that calls ``monkeypatch.undo()`` mid-body cannot revert
    this suite-isolation patch and re-expose the real log — mirrors
    ``_isolate_alert_queue``.
    """
    mp = pytest.MonkeyPatch()
    mp.setenv("GENESIS_MERGE_OVERRIDE_DIR", str(tmp_path / "merge_overrides"))
    # The discard guard's recovery store, for the SAME reason and by the same
    # argument: tests/test_scripts/ drives that hook too, some as subprocesses, and
    # its live default is ~/.genesis/git_discard_snapshots. Today only
    # test_git_discard_guard.py sets it locally, so nothing leaks — this is here so
    # the NEXT test that drives that guard cannot write to the operator's real
    # recovery store. Isolating one of two sibling stores was the gap.
    mp.setenv("GENESIS_DISCARD_SNAPSHOT_DIR", str(tmp_path / "git_discard_snapshots"))
    # And the SUPERSEDED knob, which is config the operator may still carry. It no
    # longer steers the store, but setting it now makes the guard print a migration
    # notice — so leaving it inherited means the suite's stderr depends on the
    # developer's environment. Same gap as the sibling store above, one level up:
    # isolating the store but not the config that talks about it.
    mp.delenv("GENESIS_DISCARD_SNAPSHOT_LOG", raising=False)
    yield
    mp.undo()


# ── Safety: a REAL awareness tick must not touch the live repo or Guardian ────
@pytest.fixture()
def quiet_live_tick():
    """For a test that runs a real ``AwarenessLoop._on_tick()``: the tick's git
    steps act on the live install, not on anything the test owns. The cheap git
    health check writes the Guardian's ``git_health.json`` verdict (under
    ``~/.genesis/shared``) and a probe file into the repository's shared ``.git``;
    the bundle publish replaces the Guardian's recovery bundle with this
    checkout's HEAD; the deep check runs fsck. Each becomes a no-op here. Their
    own tests (``tests/test_awareness/test_git_health_check.py``,
    ``tests/test_guardian/test_repo_bundle*.py``) drive them against temp repos."""
    import genesis.awareness.loop as loop_mod

    async def _no_check(*_a, **_k):
        return None

    # A fixture-owned MonkeyPatch, as the other safety fixtures here use: a test's
    # own monkeypatch.undo() must not lift this protection mid-test.
    mp = pytest.MonkeyPatch()
    mp.setattr(loop_mod, "_check_git_health", _no_check)
    mp.setattr(loop_mod, "_publish_repo_bundle_if_due", _no_check)
    mp.setattr(loop_mod, "_dispatch_git_health_deep", lambda *_a, **_k: None)
    try:
        yield
    finally:
        mp.undo()


# ── Safety: prevent tests from writing to the REAL genesis.db ────────────────
@pytest.fixture(autouse=True)
def _isolate_genesis_db_path(tmp_path):
    """Redirect ``env.genesis_db_path()`` to tmp for ALL tests.

    Same class as ``_isolate_alert_queue``: code paths that resolve the DB
    lazily (e.g. the settings gate-disable critical-observation write via
    ``get_raw_db(genesis_db_path())``) would otherwise write REAL rows the
    live server pages to the owner's Telegram when tests run from the main
    tree (from a worktree they silently mint a stray ``data/genesis.db``
    instead — measured 2026-08-19). Tests that need a DB construct their own
    in-memory connection; none legitimately resolve the install DB.
    """
    mp = pytest.MonkeyPatch()
    mp.setattr(
        "genesis.env.genesis_db_path",
        lambda: tmp_path / "isolated-genesis.db",
    )
    # The same file for child processes, and for modules that bound the name
    # before this patch (``from genesis.env import genesis_db_path``).
    mp.setenv("GENESIS_DB_PATH", str(tmp_path / "isolated-genesis.db"))
    yield
    mp.undo()


# ── Safety: isolate tests from the install's config overlays ──
@pytest.fixture(autouse=True)
def _isolate_user_config_dir(tmp_path):
    """Neutralize BOTH overlay vectors so tests never read install-local state.

    ``config/*.local.yaml`` overlays are install-local (e.g. a voice-live
    install arms ``voice_act.local.yaml`` ``mode: live``). Every loader that
    calls ``merge_local_overlay`` resolves them from two locations, and BOTH
    leak into tests unpatched — green on CI (no overlays), red or falsely green
    on a live install:

    1. **User dir** (``~/.genesis/config/*.local.yaml``) — absolute, so it leaks
       in the main tree AND in a sibling worktree. Patched by redirecting
       ``_user_config_dir`` to an empty per-test dir.
    2. **Repo-relative sibling** (``<repo>/config/*.local.yaml``) — gitignored,
       present only in the main tree, so a worktree test run structurally can't
       catch it. When a loader is called with a real repo config path (e.g.
       ``load_ego_config()`` with no args → ``repo_root()/config/ego.yaml``),
       ``_resolve_overlay_path`` falls back to the real sibling. We wrap the
       resolver so any overlay that resolves INSIDE the real repo config dir is
       redirected to the empty dir. tmp-rooted overlays (the overlay tests'
       own fixtures, and ``test_config_save``-style tests) are never touched.

    ``security/immunity.py`` binds ``_user_config_dir`` at module level (its own
    reference), so it is patched separately. The guards in
    tests/test_config_overlay.py keep this list complete and catch any NEW
    hand-rolled ``.local.yaml`` resolver that bypasses ``merge_local_overlay``.
    Independent resolvers (routing, recon, mcp settings) hold their own logic
    and are tracked for consolidation (follow-up); the MCP ``_USER_CONFIG_DIR``
    constants are excluded as too import-heavy for an every-test fixture — their
    tests self-isolate.

    Uses a fixture-OWNED ``MonkeyPatch`` rather than the shared ``monkeypatch``
    fixture: a test that calls ``monkeypatch.undo()`` mid-body (e.g.
    ``test_learned_knobs``) would otherwise also revert THIS suite-isolation
    patch — and a subsequent config read in that test would hit the real overlay.
    An independent instance we undo in teardown is immune to that.
    """
    from genesis import _config_overlay
    from genesis.env import repo_root
    from genesis.security import immunity

    mp = pytest.MonkeyPatch()
    user_dir = tmp_path / "user-config-isolated"
    mp.setattr(_config_overlay, "_user_config_dir", lambda: user_dir)
    mp.setattr(immunity, "_user_config_dir", lambda: user_dir)

    # Vector 2: neutralize the repo-relative sibling fallback.
    _orig_resolve = _config_overlay._resolve_overlay_path

    def _sandboxed_resolve(base_path):
        result = _orig_resolve(base_path)
        try:
            resolved = result.resolve()
        except (OSError, RuntimeError):  # a symlink loop (3.12 raises RuntimeError)
            return result
        # Resolve the real config dir LAZILY (repo_root() reads GENESIS_REPO_ROOT
        # per call), so a test that re-points GENESIS_REPO_ROOT after fixture
        # setup is still honored — and the deterministic regression test can aim
        # a synthetic overlay at it.
        real_config_dir = (repo_root() / "config").resolve()
        if resolved.is_relative_to(real_config_dir):
            # A real install-local overlay — redirect to the guaranteed-absent
            # isolated dir so the loader falls through to shipped defaults.
            return user_dir / result.name
        return result

    mp.setattr(_config_overlay, "_resolve_overlay_path", _sandboxed_resolve)
    # immunity.py binds `_resolve_overlay_path` at MODULE level (a by-name
    # import), so its own reference must be patched too — patching only
    # _config_overlay's attribute does not reach it (record_demotion() would
    # otherwise still fall back to the real config/ws3_immunity.local.yaml
    # sibling). Lazy importers (memory/graph_expansion, ledger/learned_knobs)
    # re-resolve against the patched _config_overlay each call, so they need no
    # separate patch. The guard test tracks module-level importers of both names.
    mp.setattr(immunity, "_resolve_overlay_path", _sandboxed_resolve)
    try:
        yield
    finally:
        mp.undo()


@pytest.fixture(autouse=True)
def _isolate_ledger_write_failures():
    """Reset the ledger writer + grader failure counters around every test.

    ``genesis.ledger.writers._write_failures`` (P1b) and the P2 grader's
    ``_metric_vanished`` / ``_grade_failed`` are process-global Counters —
    correct for production (they accumulate since process start, read by
    ``_compute_alerts``), but they leak across tests: a hook/grader-failure
    test would otherwise make an unrelated health-alert test see a stray
    ``ledger:write_failed`` / ``ledger:grade_failed`` alert. Clear before and
    after each test.
    """
    from genesis.ego import proposals as _ego_proposals
    from genesis.ledger import cells as _ledger_cells
    from genesis.ledger import grader as _ledger_grader
    from genesis.ledger import writers as _ledger_writers

    _ledger_writers._write_failures.clear()
    _ledger_grader._reset_grade_failure_counts_for_tests()
    _ledger_cells._reset_cell_counters_for_tests()
    _ego_proposals._reset_arbitration_failures_for_tests()
    yield
    _ledger_writers._write_failures.clear()
    _ledger_grader._reset_grade_failure_counts_for_tests()
    _ledger_cells._reset_cell_counters_for_tests()
    _ego_proposals._reset_arbitration_failures_for_tests()


@pytest.fixture
async def db():
    """In-memory SQLite database with all tables created and seeded."""
    from genesis.db.connection import SerializedConnection
    from genesis.db.schema import create_all_tables, seed_data

    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA foreign_keys=ON")
    await create_all_tables(conn)
    await seed_data(conn)
    await conn.commit()
    wrapped = SerializedConnection(conn)
    yield wrapped
    await wrapped.close()


@pytest.fixture
async def file_db(tmp_path):
    """Seed an isolated SQLite file for tests that open a second connection."""
    from genesis.db.connection import get_db
    from genesis.db.schema import create_all_tables, seed_data

    conn = await get_db(tmp_path / "genesis.db")
    try:
        await create_all_tables(conn)
        await seed_data(conn)
        await conn.commit()
        yield conn
    finally:
        await conn.close()


@pytest.fixture(autouse=True)
def _guard_db_crud_not_mocked():
    """Pin the test that leaks a Mock onto a real ``genesis.db.crud`` function.

    A bare ``obs_crud.create = AsyncMock()`` — assigning a mock to a real module
    attribute *without* ``monkeypatch``/``patch`` — is never restored. It then
    silently poisons the shared ``db`` fixture for the rest of the session:
    inserts return a truthy Mock but write nothing, so a distant victim test
    reads 0 rows and fails mysteriously (cost us a multi-session hunt). This
    guard makes the leak fail at the *offending* test instead.

    Scoped to ``observations`` (the proven hotspot + highest-traffic crud
    module). Autouse fixtures tear down *after* explicitly-requested fixtures,
    so a legitimate ``monkeypatch.setattr(obs_crud, …)`` is already restored
    when this check runs — no false positives. Cost: one ``isinstance`` sweep
    of one small module's namespace per test.

    Caveat: a *session*/*module*-scoped fixture that patches ``obs_crud`` and is
    still active during a later function-scoped test's teardown would trip this
    guard (no such fixture exists today). Use function scope, or set the mock on
    a local object, if you ever need one.
    """
    from unittest.mock import Mock

    import genesis.db.crud.observations as obs_crud

    yield
    leaked = sorted(
        name
        for name, obj in vars(obs_crud).items()
        if not name.startswith("__") and isinstance(obj, Mock)
    )
    if leaked:
        raise AssertionError(
            "Test leaked unittest.mock object(s) onto real module "
            f"genesis.db.crud.observations: {leaked}. Use monkeypatch.setattr "
            "or `with patch(...)` so the patch is restored, or set the mock on a "
            "local mock object — never assign to the real module attribute."
        )


@contextlib.contextmanager
def process_running_as(path):
    """A live process whose ``/proc/<pid>/exe`` is ``path``, killed on exit.

    The stand-in is a copy of bash, never of a coreutil: on Ubuntu 26.04 those are
    one multicall binary that picks its applet from the executable's name, so a
    copy of ``sleep`` under another name exits at once and a test watching for it
    passes or fails on a process that is already gone. The handshake is the proof
    that this one got as far as running.
    """
    shutil.copy2(shutil.which("bash"), path)
    with subprocess.Popen(
        [str(path), "-c", "echo ready; read -t 30"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as proc:
        try:
            assert proc.stdout.readline() == b"ready\n", f"{path} did not stay running"
            assert os.path.realpath(f"/proc/{proc.pid}/exe") == os.path.realpath(path)
            yield proc
        finally:
            proc.kill()


def private_module(name: str, path):
    """Load ``path`` as a PRIVATE module without leaking ``name`` to everyone.

    A test wanting its own instance of a script registers it in ``sys.modules``
    before ``exec_module`` so that anything the module imports BY ITS OWN NAME
    during exec resolves to THIS copy rather than a previously-registered one
    (measured: a self-importing module sees the private instance). The trap is
    leaving it registered afterwards.

    Registering BEFORE exec is also what lets a ``@dataclass`` decorate at all,
    when the module carries ``from __future__ import annotations``:
    ``dataclasses._is_type`` dereferences ``sys.modules.get(cls.__module__)``,
    which is ``None`` for an unregistered module. Do not take that on trust from
    this docstring — ``tests/test_private_module.py`` locks it, and deleting the
    ``sys.modules[name] = mod`` line below fails there.

    Leaving the name registered is the leak this exists to prevent: pytest
    imports every test module at COLLECTION, so the last registration wins for
    the session, and a ``monkeypatch.setattr`` can then land on a different
    object than a call-time ``from <name> import ...`` resolves. Two locks in
    ``tests/test_hooks/test_escalation_cap.py`` assert exactly that for
    ``review_state`` and ``review_scope``.

    Prefer this over hand-rolling register/exec/restore: N call sites each
    remembering to restore is a convention, and conventions break one instance
    at a time.

    LIMIT, and it is real, because the instruction to prefer this helper routes
    you into it. A class defined in the loaded module resolves its string
    annotations against whatever ``sys.modules`` holds AFTER the restore, and the
    restore has TWO branches with different — and differently dangerous —
    outcomes for an annotation naming a module-level symbol:

    * name previously UNBOUND -> the entry is popped, and
      ``typing.get_type_hints`` (plus anything built on it: pydantic,
      ``inspect.signature(eval_str=True)``) raises ``NameError``. Loud.
    * name previously BOUND -> the PREVIOUS object is put back, so resolution
      SUCCEEDS against the canonical module and returns a same-named class from
      a different module object. Silent, and worse for that reason.

    ``dataclasses.fields`` is unaffected in both. Documented rather than locked,
    deliberately: the test that once pinned these two branches had to exec every
    carrier under ``scripts/`` to find them, which pulled a module-level
    ``load_dotenv(override=True)`` into the test process and replaced environment
    variables for everything collected after it — a worse defect than the caveat
    it was verifying. An earlier revision of this paragraph also asserted the
    first outcome unconditionally, which is wrong about the second — and the
    second is the SILENT one, which is why it is written down here.

    So if the script under test needs late annotation resolution, it is not a
    private-module candidate. (An earlier revision also claimed the opposite of
    the limit entirely — "5/5, no failures" — from four modules picked by hand
    for being easy to exec rather than from the population. Recorded because the
    convenience sample IS the failure mode, and it becomes invisible the moment
    it is written as a number.)
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:  # pragma: no cover - real files always resolve
        raise ImportError(f"cannot load {name} from {path}")
    mod = importlib.util.module_from_spec(spec)
    sentinel = object()
    previous = sys.modules.get(name, sentinel)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        # Restore in BOTH directions: put back what was there, or remove the
        # entry entirely if the name was previously unbound. Leaving our copy
        # registered when nothing was there before is the same leak, one step
        # removed — the next importer would silently get this private instance.
        if previous is sentinel:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous
    return mod


def require_access_denied(path) -> None:
    """Skip unless THIS process is actually stopped by ``path``'s mode bits.

    Probes the path that was chmod'd, not some writable neighbour of it — a
    probe aimed at the wrong path reports "denied" from a directory nobody
    restricted, which skips every run and pins nothing. Directories are probed
    by listing, files by opening, because those are the operations the callers
    rely on being refused.

    Any test that chmods a directory or file and then asserts on the failure is
    resting on a premise the environment can void: root and anything holding
    CAP_DAC_OVERRIDE write straight through mode bits, and CI containers
    routinely run as root. There the operation SUCCEEDS, and the test either
    fails for an unrelated reason or — worse — passes vacuously, having
    asserted that nothing went wrong in a run where nothing was ever blocked.

    Shared rather than repeated: the same premise underpins several chmod-based
    tests across the suite, and a lesson applied only where it was learned
    leaves the rest of the population exactly as it was.

    Restores nothing and mutates nothing — call it AFTER chmod, before the
    assertions, and let the caller's own ``finally`` restore the mode.
    """
    import pathlib

    p = pathlib.Path(path)
    try:
        if p.is_dir():
            list(p.iterdir())
        else:
            p.open("rb").close()
    except OSError:
        return  # genuinely denied — the premise holds
    pytest.skip(f"this process reads through mode bits on {p} (root / CAP_DAC_OVERRIDE)")


@pytest.fixture
async def empty_db():
    """In-memory SQLite database with tables but no seed data."""
    from genesis.db.connection import SerializedConnection
    from genesis.db.schema import create_all_tables

    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA foreign_keys=ON")
    await create_all_tables(conn)
    await conn.commit()
    wrapped = SerializedConnection(conn)
    yield wrapped
    await wrapped.close()


#: The breadcrumb's path, and the pid of the pytest session that OWNS it.
ACTIVE_TEST_FILE_ENV = "GENESIS_ACTIVE_TEST_FILE"
ACTIVE_TEST_OWNER_ENV = "GENESIS_ACTIVE_TEST_OWNER"


def _claim_active_test_breadcrumb():
    """Take the breadcrumb for THIS process, unless a parent pytest already has it.

    The path arrives through ``os.environ``, and this repo's own suite launches
    NESTED pytest runs that inherit it -- ``test_pytest_lock`` and
    ``test_proactive_hook_bounded_output`` both spawn a child with
    ``{**os.environ, ...}``. Without an owner every one of those children writes
    ITS node ids over the outer session's file, so after the child exits a hard
    crash in the still-running outer test is reported under the child's last
    test: a confident, wrong name, which is worse than no name at all.

    The owner pid is exported, so a child inherits it and sees a value that is
    not its own pid -- that comparison, not the mere presence of a variable, is
    what makes a nested run stand down. The idiom already exists here:
    ``pytest_lock``'s HELD_ENV does the same job for the box-wide lock, and its
    tests pop it precisely so a child stops mistaking itself for the outer run.

    Under ``pytest-xdist`` every worker is a child that inherits the owner, so
    no worker writes the breadcrumb. The controller owns it instead: xdist
    re-fires ``pytest_runtest_logstart``/``logfinish`` there for every worker's
    test, so the file lists every test in flight (see ``pytest_runtest_logfinish``).
    """
    if not os.environ.get(ACTIVE_TEST_FILE_ENV):
        return
    if os.environ.get(ACTIVE_TEST_OWNER_ENV):
        return  # inherited: an outer pytest owns it, and we are nested
    os.environ[ACTIVE_TEST_OWNER_ENV] = str(os.getpid())


def _owns_active_test_breadcrumb():
    """True only for the process that claimed the breadcrumb.

    Re-read from the environment on every write rather than cached, so a test
    that manipulates these variables sees the effect it asked for, and so the
    failure direction is silence rather than a wrong name.
    """
    return os.environ.get(ACTIVE_TEST_OWNER_ENV) == str(os.getpid())


# Guarded like everything else on this path. The hook below is documented
# best-effort throughout, and this is the one line that runs at IMPORT time --
# where a raise is not a failed test, it is a collection error that takes the
# whole suite down. A breadcrumb is a diagnostic; it never gets to be fatal.
with contextlib.suppress(Exception):  # see the best-effort note above
    _claim_active_test_breadcrumb()


# The box lock this session holds, for the per-test hooks below (they get no
# ``config``). Set in ``pytest_configure``; ``BoxLock.note`` is a no-op unless
# this process actually holds the lock.
_BOX_LOCK = None

_NO_TIMEOUT_WARNING = (
    "genesis: pytest-timeout is not active (not installed, or disabled with "
    "-p no:timeout), so the per-test timeout in pyproject.toml does nothing: a "
    "hung test runs until killed and holds the box-wide test lock (every other "
    "session's pytest waits). Install it into this venv: pytest-timeout, or the "
    "package's [test] extra."
)


def pytest_sessionstart(session):
    """Say LOUDLY, at the top of the run, when no per-test timeout applies.

    pytest's own signal for this is ``Unknown config option: timeout`` in the
    warnings summary at the END of the run, which is exactly when it no longer
    helps. bootstrap installs the ``[test]`` extra as a non-fatal step
    (``install_runtime_extras``), so a venv can still lack the plugin when that
    step failed or before the first update that ran it; a hang observed on
    2026-10-11 held the box lock for about 40 minutes in a venv without it.
    """
    _note_real_home_at_start(session.config)
    config = session.config
    if config.pluginmanager.hasplugin("timeout"):
        return
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(_NO_TIMEOUT_WARNING, yellow=True, bold=True)
    else:
        sys.stderr.write(_NO_TIMEOUT_WARNING + "\n")


# CI only: whether the runner's real ~/.genesis existed when the run began. A test
# that writes the real home there (the runtime bootstrap once wrote two files on
# every local run) is named at the end instead of passing unseen. Advisory: it
# never fails the run.
_REAL_GENESIS_HOME = Path.home() / ".genesis"
_REAL_GENESIS_HOME_AT_START: bool | None = None


def _note_real_home_at_start(config) -> None:
    global _REAL_GENESIS_HOME_AT_START
    if os.environ.get("CI") and not hasattr(config, "workerinput"):
        _REAL_GENESIS_HOME_AT_START = _REAL_GENESIS_HOME.exists()


def pytest_terminal_summary(terminalreporter):
    if _REAL_GENESIS_HOME_AT_START is not False or not _REAL_GENESIS_HOME.exists():
        return
    try:
        found = sorted(str(p.relative_to(_REAL_GENESIS_HOME)) for p in _REAL_GENESIS_HOME.rglob("*"))
    except OSError as exc:
        found = [f"(could not list it: {exc})"]
    terminalreporter.section("real home written during the run (advisory)", yellow=True)
    terminalreporter.write_line(
        f"{_REAL_GENESIS_HOME} did not exist when the run began and does now, with "
        f"{len(found)} entries. A test (or a module imported during collection) "
        "wrote the real home instead of a temp one:"
    )
    for name in found:
        terminalreporter.write_line(f"  {name}")


def pytest_sessionfinish(session, exitstatus):
    """Tell a contender that the tests are done and teardown is running.

    Without this the record keeps naming the LAST test through basetemp removal
    (``pytest_unconfigure``), so a slow teardown would read as that test hung.
    """
    if _BOX_LOCK is not None:
        _BOX_LOCK.note("(session teardown)")


def pytest_runtest_logstart(nodeid, location):
    """Record the test about to run, for a crash that never writes a report.

    CI drops ``-v`` because one line per test truncated the step log at ~44% of
    the suite, which left a red run naming no failing test at all. The junit
    report carries the names instead -- except when pytest never gets to write
    it, which is exactly what a segfault, an OOM kill or ``os._exit`` inside a
    test does. This is the channel that survives that: rewritten before every
    test and fsynced, so the last successful write names the test the crash
    happened in.

    INERT unless ``GENESIS_ACTIVE_TEST_FILE`` is set, so a local run pays
    nothing, and inert in a NESTED pytest run that inherited the variable from
    an outer session (see ``_claim_active_test_breadcrumb``). Best-effort
    throughout -- a breadcrumb that could fail the suite it exists to diagnose
    would be a poor trade.
    """
    if _BOX_LOCK is not None:
        _BOX_LOCK.note(nodeid)
    path = os.environ.get(ACTIVE_TEST_FILE_ENV)
    if not path or not _owns_active_test_breadcrumb():
        return
    _IN_FLIGHT[nodeid] = None
    _write_breadcrumb(path)


def pytest_runtest_logfinish(nodeid, location):
    """Drop a finished test from the breadcrumb while others are still running.

    Serially at most one test is in flight, and when it finishes the file is left
    naming it, exactly as before: a crash between tests is "at or immediately
    after" the last one to start. Under pytest-xdist the controller re-fires both
    hooks for every worker, so up to one test per worker is in flight; the file
    then lists them all rather than whichever worker reported last.
    """
    path = os.environ.get(ACTIVE_TEST_FILE_ENV)
    if not path or not _owns_active_test_breadcrumb():
        return
    _IN_FLIGHT.pop(nodeid, None)
    if _IN_FLIGHT:
        _write_breadcrumb(path)


# Tests started and not yet finished, in start order (a dict keeps it).
_IN_FLIGHT: dict[str, None] = {}


def pytest_runtest_logreport(report):
    """A test whose pytest-xdist worker crashed never gets a logfinish: xdist
    reports it once, with ``when="???"``. Drop it then, or every later rewrite
    would list a dead test as still running."""
    if report.when != "???" or report.nodeid not in _IN_FLIGHT:
        return
    path = os.environ.get(ACTIVE_TEST_FILE_ENV)
    if not path or not _owns_active_test_breadcrumb():
        return
    _IN_FLIGHT.pop(report.nodeid, None)
    if _IN_FLIGHT:
        _write_breadcrumb(path)


def _write_breadcrumb(path: str) -> None:
    try:
        # surrogateescape, and `except Exception`, because a node id is not
        # guaranteed to be encodable. On POSIX a filename carrying a non-UTF-8
        # byte reaches this hook as a surrogate (os.fsdecode(b"tests/\xff.py")),
        # and a strict write raises UnicodeEncodeError -- which `except OSError`
        # does NOT catch, so a best-effort diagnostic would abort pytest with an
        # internal error BEFORE the test ran. The whole point of this hook is to
        # be readable after a crash; being the crash is the one outcome it may
        # not have.
        with open(path, "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write("".join(f"{n}\n" for n in _IN_FLIGHT))
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:  # noqa: BLE001 - see above: this may never fail the suite
        pass
