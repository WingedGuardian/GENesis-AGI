"""zero-drop run record — shape validation, writing, and reading.

This module owns the contract and implementation of ``last_run.json`` so that
``zero_drop_tools.py`` can import from it rather than reaching into the worker.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from genesis.env import genesis_home
from genesis.session_awareness.zero_drop import FUTURE_SKEW_TOLERANCE

logger = logging.getLogger(__name__)

ALL_CLASSES = ("unpushed_branch", "pushed_no_pr", "dirty_worktree")

LOCK_FILENAME = "detector.lock"
LAST_RUN_FILENAME = "last_run.json"
ALERT_SOURCE = "zero_drop_detector"
BLIND_SOURCE = "zero_drop_detector_blind"
ALERT_TYPE = "infrastructure_alert"

#: Every source whose open alert row describes a condition that persists until
#: the detector reads it gone. The morning report keeps counting these toward
#: Standing Items while they stay open (``confirm_delivery``).
PERSISTENT_ALERT_SOURCES = (ALERT_SOURCE, BLIND_SOURCE)
HEARTBEAT_SUBSYSTEM = "zero_drop"

FAILED_RETRY_FLOOR_MINUTES = 5


def _zero_drop_root() -> Path:
    return genesis_home() / "zero_drop"


def last_run_path() -> Path:
    return _zero_drop_root() / LAST_RUN_FILENAME


def _now() -> str:
    return datetime.now(UTC).isoformat()


# The shape the record WRITER emits (see the record dict at the end of _run_locked).
# Validating the container alone is not enough: callers do not just read these
# values, they call methods on them, so a field of the wrong type is a crash
# rather than a smaller answer. Two measured instances, which is why this is a
# table and not another `isinstance` at a use site:
#
#   * `zero_drop_tools.py` calls `.items()` on `degraded` — a list or a string
#     raises AttributeError out of a read-only status tool.
#   * `_within_minutes` catches only ValueError, but `fromisoformat` raises
#     TypeError on every non-string, and it runs as the FIRST statement of
#     _run_locked — so a malformed record kills the whole sweep before it does
#     any work. A detector that goes silent is the exact failure this subsystem
#     exists to prevent, so this one matters more than the crash that was
#     reported.
#
# `duration_s` and `open_findings` deliberately exclude bool: `isinstance(True,
# int)` is True, and a duration of `True` is not a duration.
_LAST_RUN_SHAPE: dict[str, type | tuple[type, ...]] = {
    "run_id": str,
    "computed_at": str,
    "trigger": str,
    "mode": str,
    "status": str,
    "duration_s": (int, float),
    "base_ref": str,
    "repo_path": str,
    "stages": dict,
    "degraded": dict,
    "notes": list,
    "applied": dict,
    "counts_by_status": dict,
    "open_findings": int,
    "coverage": str,
    "frozen_classes": list,
    "alert": str,
    "blind_alert": str,
}


MALFORMED_RECORD_KEY = "last_run_record"


def _validate_last_run(data: dict) -> dict:
    """Drop fields whose type is not the writer's, and declare that we did.

    The fail direction is the whole point. Coercing a wrong-shaped value to a
    clean empty — `degraded = x or {}` — is what produced the reported bug: an
    empty-but-wrong `degraded` made `blind` read False, so a detector that
    could not read its own run record advertised a clean board. Here a
    violation ADDS to `degraded`, so every surface that asks "is this thing
    blind?" gets True.

    Dropping rather than repairing is deliberate: an absent field makes callers
    take their existing never-ran path, which they already handle, whereas a
    substituted value would be a number nobody measured.
    """

    def wrong(value: object, expected: type | tuple[type, ...]) -> bool:
        if isinstance(value, bool):
            return True
        return not isinstance(value, expected)

    bad = sorted(
        k
        for k, expected in _LAST_RUN_SHAPE.items()
        if k in data and data[k] is not None and wrong(data[k], expected)
    )
    if not bad:
        return data
    logger.warning(
        "zero_drop last_run.json has %d field(s) of the wrong type: %s",
        len(bad),
        ", ".join(bad),
    )
    out = {k: v for k, v in data.items() if k not in bad}
    existing = out.get("degraded")
    degraded = dict(existing) if isinstance(existing, dict) else {}
    degraded[MALFORMED_RECORD_KEY] = f"unreadable field(s): {', '.join(bad)}"
    out["degraded"] = degraded
    return out


def read_last_run() -> dict:
    """The previous run's stage accounting, or ``{}`` if there is none.

    The reader's contract is that an EMPTY result means "the detector has not
    run", never "nothing is stranded" — every surface must render the
    ``computed_at`` age beside any zero.

    Field types are validated here rather than at each use site, because both
    consumers — the status tool and the sweep's own debounce — were reading
    fields they never checked, and a third caller would have had to remember
    the same thing. See `_validate_last_run` for the fail direction.
    """
    try:
        data = json.loads(last_run_path().read_text())
        if isinstance(data, dict):
            return _validate_last_run(data)
    except FileNotFoundError:
        pass  # never run here — the honest empty state, not a fault
    except Exception:
        logger.warning("zero_drop last_run.json unreadable", exc_info=True)
    return {}


def _within_minutes(ts: str | None, minutes: int) -> bool:
    """Is *ts* less than *minutes* old? Anything unreadable answers False."""
    if not ts:
        return False
    try:
        then = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return False
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    age = (datetime.now(UTC) - then).total_seconds()
    if age < -FUTURE_SKEW_TOLERANCE.total_seconds():
        logger.warning("zero_drop last_run.json is dated %.0fs in the FUTURE", -age)
        return False
    return age < minutes * 60


def _atomic_write_json(path: Path, data: dict) -> None:
    """Replace *path* with *data*, or leave the previous contents intact.

    ``os.replace`` is the atomic half; the ``fsync`` is the durable half (a
    rename can land before the bytes on a crash, leaving a zero-length record
    that ``read_last_run`` would report as "the detector never ran"). The temp
    file is removed on any failure so a repeatedly-failing write cannot litter
    the state directory.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, default=str).encode()
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:  # closes fd even on error
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, str(path))
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _write_failure_record(*, trigger: str, mode: str, exc: BaseException) -> None:
    """Replace the run record with one that says the sweep FAILED.

    Deliberately minimal on the MEASUREMENT keys: no ``stages``, no
    ``counts_by_status``, no ``open_findings``. Nothing was measured, and a
    failure record carrying those would read as a sweep that looked and found
    nothing — the exact "confident stale zero" this subsystem exists to stop.
    ``degraded`` is populated so every surface asking "is this blind?" gets
    True, and ``computed_at`` is stamped because a run DID happen: without it
    ``_freshness`` reports "never run", which is a different and false claim.

    But ``coverage`` and ``frozen_classes`` are SCOPE claims, not measurements,
    and omitting them is not neutral — which is this function's own generator
    biting it one review later. ``zero_drop_tools`` reads
    ``last_run.get("frozen_classes") or []``, so an omission renders as ``[]``:
    a positive, checkable assertion that NOTHING is frozen, published at the
    precise moment everything is. That is the mirror of the claim
    ``_maintain_blind_alert`` was just fixed to stop making, and the same
    sentence applies — a checkable runtime claim that contradicts the code is
    worse than a vaguer one. After a failed sweep the true value is known
    exactly and for free: every class is frozen, so say so.

    Never raises. A failure inside the failure path would replace the original
    exception with a less informative one, and the sweep's own report is what
    the caller is about to return.
    """
    try:
        _atomic_write_json(
            last_run_path(),
            {
                "version": 1,
                "computed_at": datetime.now(UTC).isoformat(),
                "trigger": trigger,
                "mode": mode,
                "status": "failed",
                "degraded": {"sweep_failed": f"{type(exc).__name__}: {exc}"[:300]},
                "coverage": f"FROZEN: {','.join(ALL_CLASSES)}",
                "frozen_classes": list(ALL_CLASSES),
                "notes": ["record replaced by a FAILED sweep — nothing was measured"],
            },
        )
    except Exception:
        logger.warning("zero_drop could not record its own failure", exc_info=True)


def _assert_sums(leg: dict, denominator: str, degraded: dict, leg_name: str) -> None:
    """Every item must land in exactly ONE terminal stage. Checked where it is
    PUBLISHED, not only where it is computed.

    The invariant was asserted in the classifier's unit tests and nowhere near
    the record that reaches ``last_run.json`` and ``zero_drop_status`` — so a
    caller that broke it (by folding metadata into the same dict, say) would
    leave every test green while the published arithmetic stopped adding up.
    An audit you cannot add up is exactly what this subsystem refuses to
    publish, and the check belongs on the artifact, not on an intermediate.

    A mismatch DEGRADES the leg rather than raising: the findings are real
    either way, and losing the whole sweep over a bookkeeping error would trade
    a wrong denominator for no board at all.
    """
    terminal = leg.get("terminal") or {}
    total = terminal.get(denominator)
    counted = sum(v for k, v in terminal.items() if k != denominator and isinstance(v, int))
    if total is not None and counted != total:
        degraded[f"{leg_name}_accounting"] = (
            f"stage counts do not sum to {denominator}: {counted} counted vs {total} — "
            "the suppression audit for this leg is not trustworthy"
        )
        logger.error(
            "zero_drop %s stages do not sum: %s counted vs %s %s",
            leg_name,
            counted,
            total,
            denominator,
        )
