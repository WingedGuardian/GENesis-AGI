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
so it is kept 30 s: two tabs, or the overview and the Backup tab, share one. The
collector reads the reading's identity (HEAD, origin/main, live and local main,
genesis-server's invocation, an update's state files, the deploy manifest and the
host's state file) before and after it reads, and marks a reading that spans a
move. Only a reading that did not span one is kept, and a kept reading is served
only while a fresh identity equals the one it read; a request queued behind a
reading checks the same way. When the identity cannot be read the kept reading
stands for the TTL alone. Worktree edits are not in the identity: their rows are
bounded by the TTL, and the page shows the reading's time. ``invalidate()``
retires the kept reading without waiting for a reading in progress (the update
check calls it after a fetch); a reading begun before the retirement is not kept.
"""

from __future__ import annotations

import threading
import time

from flask import jsonify

from genesis.dashboard._blueprint import blueprint
from genesis.dashboard.auth import has_internal_bearer, is_authenticated

_CACHE_TTL_S = 30.0
_lock = threading.Lock()  # one reading at a time
_generation_lock = threading.Lock()  # held for an increment only
_generation = 0
_cached: tuple[float, int, dict] | None = None


def invalidate() -> None:
    """Retire the kept reading. Never waits for a reading in progress (that can
    take as long as the status script's 20 s bound): it only moves the generation
    on, and a reading begun under the old one is not kept."""
    global _generation
    with _generation_lock:
        _generation += 1


def _reading() -> dict:
    """The kept reading while it is younger than the TTL, not retired, and its
    identity still holds; otherwise a new one. One computation at a time: a second
    request waits for it, then checks the identity like any other request. With
    no identity the kept reading stands for the TTL alone: a wedged git or systemd
    is when a reading is slowest, so it must not cost every queued request a
    reading of its own."""
    global _cached
    from genesis.env import genesis_home, repo_root
    from genesis.observability.snapshots import deployed_state as ds

    with _lock:
        with _generation_lock:
            generation = _generation
        repo, home = repo_root(), genesis_home()
        if (
            _cached is not None
            and _cached[1] == generation
            and time.monotonic() - _cached[0] < _CACHE_TTL_S
        ):
            now = ds.identity(repo, home)
            if now is None or now == _cached[2].get("identity"):
                return _cached[2]
        reading = ds.collect(repo, home)
        # A reading that spanned a move is served once and never kept.
        _cached = (
            (time.monotonic(), generation, reading) if reading.get("settled") is not False else None
        )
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
