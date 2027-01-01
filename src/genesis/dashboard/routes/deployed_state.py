"""GET /api/genesis/deployed-state: what this machine runs and holds that
origin/main does not (genesis.observability.snapshots.deployed_state).

Behind the dashboard's network gate (``/api/genesis/`` is refused to untrusted
peers; this route is not one of the few open from any network). Detail, which
names commit subjects, branches and edited files, goes to the same callers as the
dashboard's terminal (routes/terminal.py): the internal bearer, or a caller that
``is_authenticated`` admits, which is everyone the network gate admits when no
dashboard password is set and a logged-in session when one is (owner ruling,
2026-12-30). Everyone else gets the counts-only ``summary``.

The reading takes about 2-3 s (a status script, the engine and a few git reads),
so it is kept 30 s: two tabs, or the overview and the Backup tab, share one. It is
kept only while what it describes has not moved: each request first takes a cheap
fingerprint (HEAD and origin/main, genesis-server's invocation, whether an update's
state files exist) and reads afresh when it differs from the kept reading's. A
fingerprint that cannot be taken leaves the reading to the TTL alone, and a request
queued behind a reading takes that reading. ``invalidate()`` retires it without waiting for a reading in
progress (the update check calls it after a fetch); a reading begun before the
retirement is not kept.
"""

from __future__ import annotations

import subprocess
import threading
import time

from flask import jsonify

from genesis.dashboard._blueprint import blueprint
from genesis.dashboard.auth import has_internal_bearer, is_authenticated

_CACHE_TTL_S = 30.0
#: Bounds each fingerprint read, as the watchdog bounds its systemctl reads: a
#: wedged git or systemd must not hold the one-reading lock for long.
_FINGERPRINT_TIMEOUT_S = 5
_lock = threading.Lock()  # one reading at a time
_generation_lock = threading.Lock()  # held for an increment only
_generation = 0
_cached: tuple[float, int, tuple | None, dict] | None = None


def invalidate() -> None:
    """Retire the kept reading. Never waits for a reading in progress (that can
    take as long as the status script's 20 s bound): it only moves the generation
    on, and a reading begun under the old one is not kept."""
    global _generation
    with _generation_lock:
        _generation += 1


def _server_invocation() -> str | None:
    """genesis-server's InvocationID (empty while it is not running), or None when
    systemd cannot be asked."""
    from genesis.util.systemd import systemctl_env

    try:
        proc = subprocess.run(
            ["systemctl", "--user", "show", "genesis-server", "-p", "InvocationID", "--value"],
            capture_output=True,
            text=True,
            timeout=_FINGERPRINT_TIMEOUT_S,
            env=systemctl_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _fingerprint() -> tuple | None:
    """What the kept reading describes, read cheaply: HEAD and origin/main, the
    server's invocation, and whether an update's state files exist. None when a
    part cannot be read; such a fingerprint vouches for nothing."""
    from genesis.env import genesis_home, repo_root
    from genesis.observability.git_health import _run_git

    rc, out, _ = _run_git(
        repo_root(), "rev-parse", "HEAD", "refs/remotes/origin/main", timeout=_FINGERPRINT_TIMEOUT_S
    )
    invocation = _server_invocation()
    if rc < 0 or invocation is None:  # -1 timeout, -2 could not run
        return None
    home = genesis_home()
    updating = tuple(
        (home / name).exists() for name in ("update_state.json", "update_in_progress.pid")
    )
    return (rc, out, invocation, updating)


def _reading() -> dict:
    """The kept reading, recomputed when older than the TTL, retired, or when what
    it describes moved. One computation at a time: a second request waits for it
    instead of starting another, and takes that reading when it finished after the
    request arrived (it is as fresh as one this request would take). With no
    fingerprint the kept reading stands for the TTL alone, as before fingerprints:
    a wedged git or systemd is when a reading is slowest, so it must not cost every
    queued request a reading of its own."""
    global _cached
    arrived = time.monotonic()
    with _lock:
        with _generation_lock:
            generation = _generation
        if _cached is not None and _cached[1] == generation and _cached[0] >= arrived:
            return _cached[3]
        fingerprint = _fingerprint()
        if (
            _cached is not None
            and _cached[1] == generation
            and (fingerprint is None or _cached[2] == fingerprint)
            and time.monotonic() - _cached[0] < _CACHE_TTL_S
        ):
            return _cached[3]
        from genesis.env import genesis_home, repo_root
        from genesis.observability.snapshots.deployed_state import collect

        reading = collect(repo_root(), genesis_home())
        _cached = (time.monotonic(), generation, fingerprint, reading)
        return reading


@blueprint.route("/api/genesis/deployed-state")
def deployed_state():
    from genesis.observability.snapshots.deployed_state import summary

    reading = _reading()
    # is_authenticated, not has_verified_credential, on purpose: the owner ruled
    # this card opens to the same callers as the dashboard terminal (2026-12-30).
    # It is a GET with no CORS headers, so another origin cannot read it.
    if has_internal_bearer() or is_authenticated():
        return jsonify({**reading, "detail_hidden": False})
    return jsonify(summary(reading))
