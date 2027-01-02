"""Bound how long a leftover thread can hold a stopping server open (#6291).

After the runtime has shut down, ``asyncio.run`` still joins every
default-executor thread (Python 3.12's ``Runner.close``: up to
``THREAD_JOIN_TIMEOUT``, 300 s) and the interpreter's exit joins every
executor thread and every non-daemon thread with no limit. A whole-transcript
parse cancelled at a stop held one server open 45-90 s, and systemd killed one
stop at its 90 s limit.

``arm`` starts a daemon thread. A daemon thread still runs during those joins
and the atexit handlers (they wait with the GIL released), so when the bound
passes it names every
thread still alive, with the work it is running and its innermost Genesis
frame, calls ``on_expire`` (which records the cutoff), and ends the process
with ``os._exit(0)``. The database is closed before it is armed. ``os._exit``
skips atexit handlers: Genesis registers none, and the library ones are
harmless here (a CLI child's SIGTERM, which systemd's stop already sends; an
empty logging flush; selector threads; a queued cache close on an SQLite-backed
store, which survives a cut).

It is never disarmed: ``recording`` only tells it that the main thread has
written its stop records, so an expiry after that point does not write the
clean-stop record again. One lock serialises the two writers; the watchdog
waits for it at most ``_LOCK_WAIT_S``, so a main thread stalled mid-write (a
disk stall) cannot hold the bound open.

What it cannot bound: module teardown once the interpreter has begun to
finalize (a slow ``__del__`` or garbage collection), because a daemon thread
cannot run then (MEASURED on 3.12: a 4 s ``__del__`` held a 1 s watchdog's
process for 4 s, with no WARNING). ``faulthandler``'s dump, armed after the
process lock is released, still fires there and names it.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import sys
import threading
import traceback
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

logger = logging.getLogger(__name__)
# ".../genesis/" of the package itself, resolved at import (never on the way out).
_PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep

_lock = threading.Lock()
# How long an expiry waits for the main thread's record lock (it holds it for two
# small atomic writes; only a disk stall takes longer).
_LOCK_WAIT_S = 5.0
_recorded = False
_armed: threading.Thread | None = None


def _callable_name(fn) -> str:
    """The function a worker runs, through ``asyncio.to_thread``'s wrapping
    (``partial(Context.run, func, *args)``) and any other partials."""
    for _ in range(8):
        if not isinstance(fn, functools.partial):
            break
        if getattr(fn.func, "__name__", "") == "run" and fn.args and callable(fn.args[0]):
            fn = fn.args[0]
        else:
            fn = fn.func
    return getattr(fn, "__qualname__", repr(fn))


def _work_item_fn(frame) -> str:
    """The callable a ``concurrent.futures`` worker is running, or ""."""
    while frame is not None:
        if frame.f_code.co_name == "run" and "concurrent/futures" in frame.f_code.co_filename:
            fn = getattr(frame.f_locals.get("self"), "fn", None)
            if fn is not None:
                return _callable_name(fn)
        frame = frame.f_back
    return ""


def _innermost_genesis_frame(frame) -> str:
    """The innermost frame in the genesis package itself (not the venv's
    libraries, which may sit under a directory also named genesis)."""
    for entry in reversed(traceback.extract_stack(frame)):
        if entry.filename.startswith(_PACKAGE_ROOT):
            return f"{entry.filename[len(_PACKAGE_ROOT) :]}:{entry.lineno} {entry.name}"
    return ""


def _is_shutdown_helper(frame) -> bool:
    """asyncio's own thread that joins the default executor for Runner.close."""
    while frame is not None:
        if frame.f_code.co_name == "_do_shutdown" and "asyncio" in frame.f_code.co_filename:
            return True
        frame = frame.f_back
    return False


def holders() -> list[str]:
    """One line per live non-daemon thread other than the main thread."""
    frames = sys._current_frames()
    lines = []
    for thread in threading.enumerate():
        if thread.daemon or thread is threading.main_thread():
            continue
        frame = frames.get(thread.ident)
        if frame is not None and _is_shutdown_helper(frame):
            continue
        work = _work_item_fn(frame) if frame is not None else ""
        where = _innermost_genesis_frame(frame) if frame is not None else ""
        lines.append(f"thread={thread.name} work={work or '-'} at={where or '-'}")
    return lines


@contextlib.contextmanager
def recording() -> Iterator[None]:
    """Hold while the main thread writes its stop records: an expiry waits for
    it, and once it ends an expiry does not write the clean-stop record again."""
    global _recorded
    with _lock:
        yield
        _recorded = True


def arm(bound_s: float, on_expire: Callable[[list[str], bool], None]) -> None:
    """Start the watchdog once. ``on_expire(holders, recorded)`` runs on expiry,
    under the lock ``recording`` holds; whatever it does, the process exits."""
    global _armed
    if _armed is not None:
        return

    def _run() -> None:
        threading.Event().wait(bound_s)
        try:
            if not _lock.acquire(timeout=_LOCK_WAIT_S):
                logger.warning(
                    "Stop still held %g s after shutdown, and the main thread has held its "
                    "record lock %g s; ending the process without recording the cutoff",
                    bound_s,
                    _LOCK_WAIT_S,
                )
                return
            try:
                try:
                    lines = holders()
                except Exception as exc:
                    lines = [f"holders unavailable: {exc!r}"]
                logger.warning(
                    "Stop still held %g s after shutdown by %d thread(s); ending the process",
                    bound_s,
                    len(lines),
                )
                for line in lines:
                    logger.warning("Stop held by %s", line)
                try:
                    on_expire(lines, _recorded)
                except Exception:
                    logger.error("Recording the stop cutoff failed", exc_info=True)
            finally:
                _lock.release()
        finally:
            logging.shutdown()
            os._exit(0)

    _armed = threading.Thread(target=_run, name="exit-watchdog", daemon=True)
    _armed.start()


def _reset() -> None:
    """Tests only: forget an earlier arm (the thread itself cannot be stopped)."""
    global _armed, _recorded
    _armed = None
    _recorded = False
