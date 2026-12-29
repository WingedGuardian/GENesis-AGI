"""Owned-child check for ``set_oom_score_adj`` (#4110).

Kernel semantics on Linux: an unprivileged writer may raise
``oom_score_adj`` freely and may lower it down to the inherited
``oom_score_adj_min``; only a write below that floor needs
CAP_SYS_RESOURCE. This is the bounded regression control for the corrected
docstring/template claim: raise,
allowed decrease, and below-floor refusal, all against one short-lived
child this test spawns and reaps itself. No live service is touched.

The floor is not exposed in ``/proc`` and is not the child's starting value
in general (a process that was raised unprivileged starts above its floor),
so it is discovered by a bounded binary search over the owned child using
raw ``/proc`` writes, never the helper under test: writes at or above the
floor succeed, writes below it are refused and leave the value unchanged,
which makes the predicate monotonic.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from genesis.cc import invoker as invoker_module

# tests/test_cc/conftest.py autouse-stubs ``invoker.set_oom_score_adj`` to a
# no-op so launch-path tests with fixed fake pids cannot raise a real
# process's score. This test drives the REAL helper, but only ever with the
# pid of the child it spawns below. The original function object is captured
# at import time, before any fixture runs, and restored explicitly.
_real_set_oom_score_adj = invoker_module.set_oom_score_adj

_CAP_SYS_RESOURCE_BIT = 1 << 23  # CAP_SYS_RESOURCE in CapEff
_OOM_MIN = -1000
_OOM_MAX = 1000


def _read_adj(pid: int) -> int:
    return int(Path(f"/proc/{pid}/oom_score_adj").read_text())


def _try_write_adj(pid: int, score: int) -> bool:
    """Write oom_score_adj directly, bypassing the helper, and report success."""
    try:
        Path(f"/proc/{pid}/oom_score_adj").write_text(str(score))
    except OSError:
        return False
    return _read_adj(pid) == score


def _discover_floor(pid: int, writable_hi: int) -> int:
    """Lowest oom_score_adj a raw unprivileged write can reach.

    ``hi`` is always a value a write has reached; ``lo`` converges up to it.
    The predicate is monotonic: writes at or above the inherited floor
    succeed, writes below it are refused and leave the value unchanged.
    """
    lo, hi = _OOM_MIN, writable_hi
    while lo < hi:
        mid = (lo + hi) // 2
        if _try_write_adj(pid, mid):
            hi = mid
        else:
            lo = mid + 1
    return lo


def _cap_eff(pid: int) -> int | None:
    try:
        status = Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return None
    for line in status.splitlines():
        if line.startswith("CapEff:"):
            return int(line.split()[1], 16)
    return None


@pytest.mark.skipif(sys.platform != "linux", reason="oom_score_adj is Linux /proc only")
def test_set_oom_score_adj_raise_decrease_and_below_floor_refusal(monkeypatch):
    monkeypatch.setattr(invoker_module, "set_oom_score_adj", _real_set_oom_score_adj)
    set_oom = invoker_module.set_oom_score_adj

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        adj_path = Path(f"/proc/{child.pid}/oom_score_adj")
        if not adj_path.exists():
            pytest.skip("no /proc/<pid>/oom_score_adj in this environment")
        # The kernel checks the WRITER's caps, and the writer is this test
        # process (via the helper), so it is our own CapEff that decides.
        cap_eff = _cap_eff(os.getpid())
        if cap_eff is not None and cap_eff & _CAP_SYS_RESOURCE_BIT:
            # A CAP_SYS_RESOURCE holder may write below the floor (and such a
            # write resets the floor), so the refusal leg cannot be shown.
            pytest.skip("effective CAP_SYS_RESOURCE can write below the floor")

        started = _read_adj(child.pid)
        if started >= _OOM_MAX:
            pytest.skip("child already at the maximum; no raise to show")

        def write_and_read(score: int) -> int:
            assert child.poll() is None, "owned child exited unexpectedly"
            set_oom(child.pid, score)
            return _read_adj(child.pid)

        # Raise leg: raising needs no privilege.
        raised = min(_OOM_MAX, max(500, started + 1))
        assert write_and_read(raised) == raised

        # Discover the inherited floor through RAW writes, never the helper
        # under test: a floor discovered through the helper collapses onto the
        # raised value when the helper refuses every decrease, turning the
        # decrease legs below into same-value writes that pass without
        # exercising a decrease at all.
        floor = _discover_floor(child.pid, raised)
        assert floor < raised, "no decrease below the raise is available to exercise"

        # Allowed-decrease leg: from the raised value back down to the floor,
        # through the helper, so a helper that refuses decreases fails here.
        assert write_and_read(raised) == raised
        assert write_and_read(floor) == floor

        # Below-floor refusal leg: refused and left unchanged. Skipped only
        # when the floor is the bottom of the valid range, where no in-range
        # below-floor value exists to attempt.
        if floor > _OOM_MIN:
            assert write_and_read(floor - 1) == floor
    finally:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
