"""A subprocess-only offset on CLOCK_MONOTONIC, so a test need not wait for uptime.

The root tailscale watchdog helper reads ``time.clock_gettime(CLOCK_MONOTONIC)``
and refuses to restart tailscaled inside its rate-limit window (never under
300 s) measured from the daemon's start. The tests give it a stub daemon that
"started at boot" (1 us), so on a freshly booted machine (a CI runner) the real
clock sits inside that window and the helper rightly declines. Rather than skip
there, the tests run the helper with a ``sitecustomize`` on its PYTHONPATH that
adds a fixed offset to the monotonic clock only. The test process's own clock,
every other clock id and the helper's code are untouched.
"""

from __future__ import annotations

from pathlib import Path

# Far past the helper's 300 s rate-limit floor, so uptime never decides the outcome.
OFFSET_S = 10_000

_SITECUSTOMIZE = """\
import time as _time

_real = _time.clock_gettime


def _clock_gettime(clk_id):
    value = _real(clk_id)
    return value + {offset} if clk_id == _time.CLOCK_MONOTONIC else value


_time.clock_gettime = _clock_gettime
"""


def mono_offset_env(directory: Path, offset_s: int = OFFSET_S) -> dict[str, str]:
    """Write the shim into ``directory``; return the env entry that activates it.

    Merge the result into the subprocess env. It REPLACES any PYTHONPATH there,
    which suits the clean envs these tests build. The interpreter must be started
    without ``-S``/``-I``/``-E`` (a bare ``/usr/bin/python3 helper.py`` is).
    """
    shim_dir = directory / "mono_shim"
    shim_dir.mkdir(exist_ok=True)
    (shim_dir / "sitecustomize.py").write_text(_SITECUSTOMIZE.format(offset=offset_s))
    return {"PYTHONPATH": str(shim_dir)}
