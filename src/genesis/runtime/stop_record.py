"""How the server's previous run ended, recorded at the next boot (#6291).

A stop the server cannot finish leaves nothing behind: systemd kills it at its
stop timeout, or the exit watchdog (``genesis.util.exit_watchdog``) ends it, and
the journal that shows either is kept for days. This module keeps one small
file beside the clean-stop record, ``server_run.json``, whose ``phase`` moves
through one run:

- ``running``: written at boot, once the previous run's file has been read;
- ``refused``: the server refused to serve (its secrets file is unreadable);
- ``stopping``: written when the serve loop returns and shutdown begins;
- ``stopped``: written by the main thread after the event loop has ended, with
  ``clean``: whether it wrote the clean-stop record (the database closed
  cleanly and is not quarantined);
- ``cut_off``: written by the exit watchdog, with the threads it found.

The next full bootstrap of the server reads it once and records, in
``job_health``:

==================  ==============================  ================================
phase               ``server_stop``                 ``server_crash``
==================  ==============================  ================================
stopped, clean      success                         success
stopped, not clean  failure (no clean-stop record)  success
cut_off             failure, plus an observation    success
stopping            failure (the stop did not end)  success
running             nothing (no stop began)         failure (the run ended unstopped)
refused             nothing                         failure (with the reason)
absent              success when this boot found a  nothing
                    valid clean-stop record, else
                    nothing (a fresh install)
other               failure (unreadable record)     nothing
==================  ==============================  ================================

Each key records a success on a good run, so neither is failure-only (the
never-succeeded alarm's contract, ``db/crud/job_health.py``). Two cells read
generously: a stop whose process had ended but whose leftover unit processes
systemd killed reads as ``stopped``; and a ``running`` left by an older build
(one that did not write this file) reads as one crash.

The ``job_health`` records cannot fail here (they update memory and persist in
the background, where a database error is logged); the cutoff observation can,
and is then logged and skipped, since the ``server_stop`` failure already names
the threads. Only a process in the genesis-server unit reads or writes the file
(``clean_stop.own_unit``): the bridge, a terminal host and the test suite never
touch it. Nothing here raises.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from genesis.db import clean_stop

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

FILENAME = "server_run.json"
STOP_JOB = "server_stop"
CRASH_JOB = "server_crash"
OBSERVATION_TYPE = "server_stop_cutoff"
PHASES = ("running", "refused", "stopping", "stopped", "cut_off")
# A record is a few hundred bytes plus one line per held thread; anything
# larger is not one this module wrote, and is recorded as unreadable.
_MAX_BYTES = 1 << 20


def path() -> Path:
    return clean_stop.path().parent / FILENAME


def is_server() -> bool:
    return clean_stop.own_unit() == clean_stop.SERVER_UNIT


def _write(body: dict) -> None:
    from genesis.util.atomic import atomic_write_text

    atomic_write_text(path(), json.dumps(body))


def mark(phase: str, **extra: object) -> None:
    """Write ``phase`` (one of ``PHASES``) for this run. Never raises."""
    if not is_server():
        return
    try:
        _write({"phase": phase, "at": datetime.now(UTC).isoformat(), **extra})
    except Exception:
        logger.warning("Could not write the server run record (%s)", phase, exc_info=True)


def read() -> dict | None:
    """The record: ``None`` when absent, ``{"phase": "unreadable", "why": ...}``
    when it cannot be used."""
    target = path()
    try:
        with open(target, "rb") as f:
            raw = f.read(_MAX_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return {"phase": "unreadable", "why": f"could not be read ({exc})"}
    if len(raw) > _MAX_BYTES:
        return {"phase": "unreadable", "why": f"over {_MAX_BYTES} bytes"}
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return {"phase": "unreadable", "why": f"not JSON ({exc})"}
    if not isinstance(body, dict):
        return {"phase": "unreadable", "why": "not an object"}
    if body.get("phase") not in PHASES:
        return {"phase": "unreadable", "why": f"unknown phase {body.get('phase')!r}"}
    return body


async def record_previous_run(rt) -> None:
    """Record how the previous run ended, then mark this run ``running``.

    Called once from a full bootstrap, after the persisted job health is
    loaded and stale failures are cleared (so this boot's entry survives)."""
    if not is_server():
        return
    prev = read()
    try:
        if prev is not None:
            await _record_one(rt, prev)
        elif getattr(rt, "_db_check_deferred", False):
            # No run record yet (the first boot with this code), but the
            # previous stop left a valid clean-stop record.
            rt.record_job_success(STOP_JOB)
    except Exception:
        logger.warning("Could not record how the previous server run ended", exc_info=True)
    mark("running")


async def _record_one(rt, rec: dict) -> None:
    phase = rec.get("phase")
    when = str(rec.get("at", ""))
    if phase in ("stopped", "cut_off", "stopping"):
        rt.record_job_success(CRASH_JOB)
    if phase == "stopped":
        if rec.get("clean") is False:
            rt.record_job_failure(
                STOP_JOB,
                f"the stop at {when} finished without a clean-stop record "
                "(the database did not close cleanly, or is quarantined)",
                error_type="StopUnclean",
                retry=False,
            )
        else:
            rt.record_job_success(STOP_JOB)
    elif phase == "cut_off":
        threads = [str(t) for t in rec.get("threads", [])]
        rt.record_job_failure(
            STOP_JOB,
            f"the stop at {when} was cut off by the exit watchdog; held by: "
            + ("; ".join(threads) or "no thread named"),
            error_type="StopCutOff",
            retry=False,
        )
        try:
            await _observe_cutoff(rt, when, rec.get("bound_s"), threads)
        except Exception:
            # The server_stop failure above already names the threads.
            logger.warning("Could not write the stop-cutoff observation", exc_info=True)
    elif phase == "stopping":
        rt.record_job_failure(
            STOP_JOB,
            f"the stop that began at {when} did not finish (the process was killed, "
            "its shutdown raised, or the exit watchdog ended it while the stop record "
            "was being written)",
            error_type="StopUnfinished",
            retry=False,
        )
    elif phase == "running":
        rt.record_job_failure(
            CRASH_JOB,
            f"the run marked running at {when} ended with no stop (a crash, a kill, "
            "a power loss, or an older build that kept no run record)",
            error_type="RunEndedUnstopped",
            retry=False,
        )
    elif phase == "refused":
        rt.record_job_failure(
            CRASH_JOB,
            f"the server refused to serve at {when}: {rec.get('why')}",
            error_type="RunRefused",
            retry=False,
        )
    elif phase == "unreadable":
        rt.record_job_failure(
            STOP_JOB,
            f"the server run record is unreadable: {rec.get('why')}",
            error_type="RunRecordUnreadable",
            retry=False,
        )


async def _observe_cutoff(rt, when: str, bound_s: object, threads: list[str]) -> None:
    db = getattr(rt, "_db", None)
    if db is None:
        return
    from genesis.db.crud import observations

    await observations.create(
        db,
        id=str(uuid.uuid4()),
        source="server_stop",
        type=OBSERVATION_TYPE,
        content=(
            f"The server stop at {when} was still held {bound_s} s after shutdown, "
            "so the exit watchdog ended the process (#6291). Threads still running: "
            + ("; ".join(threads) or "none named")
        ),
        priority="medium",
        created_at=datetime.now(UTC).isoformat(),
    )
