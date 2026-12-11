"""The host-side io.max read for the container's cgroup (#4691).

``read_io_max`` returns a tri-state: ``entries`` (at least one real limit),
``empty`` (read fine, no limit, including a line of only ``max`` values left by
an IO relief), or ``unreadable``. Empty and unreadable must never be confused:
``read_swap_max``'s ``strip() or None`` would turn an empty file into
unreadable, which is why this is a separate helper.
"""

from __future__ import annotations

import pytest

from genesis.guardian import cgroup_ops


def _fake_run(rc: int, stdout: str = "", raise_exc: Exception | None = None):
    calls: list[tuple] = []

    async def run(*argv, timeout=None):
        calls.append(argv)
        if raise_exc is not None:
            raise raise_exc
        return rc, stdout, ""

    return run, calls


@pytest.mark.parametrize(
    ("rc", "stdout", "state", "entries"),
    [
        (0, "", "empty", []),
        (0, "\n", "empty", []),
        (0, "8:16 rbps=max wbps=max riops=max wiops=max\n", "empty", []),
        (
            0,
            "8:16 rbps=199229440 wbps=94371840 riops=max wiops=max\n",
            "entries",
            ["8:16 rbps=199229440 wbps=94371840 riops=max wiops=max"],
        ),
        (
            0,
            "8:16 rbps=max wbps=max riops=500 wiops=300\n",
            "entries",
            ["8:16 rbps=max wbps=max riops=500 wiops=300"],
        ),
        (1, "", "unreadable", []),
    ],
)
async def test_read_io_max_tri_state(monkeypatch, rc, stdout, state, entries):
    run, calls = _fake_run(rc, stdout)
    monkeypatch.setattr(cgroup_ops, "_run_subprocess", run)
    assert await cgroup_ops.read_io_max("ctr") == (state, entries)
    # Non-interactive sudo on the container's own payload cgroup file.
    assert calls == [("sudo", "-n", "cat", "/sys/fs/cgroup/lxc.payload.ctr/io.max")]


async def test_read_io_max_exception_is_unreadable(monkeypatch):
    run, _ = _fake_run(0, raise_exc=OSError("no sudo"))
    monkeypatch.setattr(cgroup_ops, "_run_subprocess", run)
    assert await cgroup_ops.read_io_max("ctr") == ("unreadable", [])
