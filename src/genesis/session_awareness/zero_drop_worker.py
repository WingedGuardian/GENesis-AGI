"""Detached zero-drop detector — the sweep loop.

Spawned fire-and-forget at SessionStart boundaries (and once a day by
disk-hygiene, so a box that starts no sessions still sweeps). It enumerates
local branches, their remote presence, full PR history and every worktree's
uncommitted state, classifies what is STRANDED, and reconciles that against
the findings store.

Why a SIBLING worker and not a repo-pulse lane: the pulse worker holds
ledger-absorb authority (``ledger_update``/follow-up completion) on live
connections. Mounting a detector inside it would put a read-only observer
inside a process that can rewrite the work stores it observes. This one can
write exactly one table plus its own state files, and that is the whole of its
authority.

The never-do list, in force by construction — the detector NEVER pushes,
fetches, opens/closes/reopens a PR, deletes a branch, unclaims work, or writes
to the ledger, follow-ups, tasks or observations-as-work. Escalation
(``consecutive_runs >= k``) sets a visibility flag and nothing else.

Discipline (repo_pulse_worker / ledger_worker lineage):

- Own short-lived DB connections; the server's SerializedConnection is never
  touched. Failures are recorded, never raised — nothing is attached to read a
  detached process's exit status.
- Global flock (``detector.lock``): the loser exits immediately.
- Debounce under the lock; a debounced worker exits silently.
- **A degraded leg freezes its classes.** If the PR listing fails or caps, or
  ls-remote fails, the branch classes are not reconciled AT ALL that run — not
  partially. Only a class swept COMPLETELY may resolve findings, because
  resolving a branch the sweep never looked at is how a detector manufactures a
  clean board, which is the exact failure it exists to prevent. A degraded run
  is also not a counted run: recurrence and escalation stand still.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import random
import re
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from genesis.db.crud import zero_drop as zd_crud
from genesis.env import genesis_db_path, genesis_home, repo_root
from genesis.session_awareness.repo_pulse_gh import list_all_prs
from genesis.session_awareness.zero_drop import (
    CLASS_DIRTY,
    CLASS_PUSHED_NO_PR,
    CLASS_UNPUSHED,
    FUTURE_SKEW_TOLERANCE,
    PUSH_ABSENT,
    PUSH_BEHIND,
    PUSH_DIVERGED,
    PUSH_EXACT,
    PUSH_UNKNOWN,
    PrIndex,
    classify_branches,
    classify_worktrees,
    index_prs_by_head,
    worktree_identity,
)
from genesis.session_awareness.zero_drop import (
    neutralise as _neutralise,
)
from genesis.session_awareness.zero_drop_config import (
    alert_priority,
    effective_mode,
    knob_int,
    load_config,
)
from genesis.session_awareness.zero_drop_git import (
    count_unique_work_commits,
    is_ancestor,
    is_safe_base_ref,
    is_shallow_repository,
    list_local_branches,
    list_remote_heads,
    list_worktrees,
    scrubbed_git_env,
    worktree_status,
)

LOCK_FILENAME = "detector.lock"
LAST_RUN_FILENAME = "last_run.json"
ALERT_SOURCE = "zero_drop_detector"
BLIND_SOURCE = "zero_drop_detector_blind"
ALERT_TYPE = "infrastructure_alert"
HEARTBEAT_SUBSYSTEM = "zero_drop"

# How long a FAILED run record suppresses the next sweep. Not the configurable
# interval: a failure must retry sooner than an hour, but not on every session
# boundary. Derived from the sweep's own MEASURED cost (~14-20s, including a
# live ls-remote and a ~1700-PR gh listing) — at this floor a persistently
# failing detector spends under 7% of wall-clock sweeping. Deliberately NOT a
# settings knob: it is a floor protecting shared resources, and the lever an
# operator actually wants is `zero_drop.enabled`.
FAILED_RETRY_FLOOR_MINUTES = 5

BRANCH_CLASSES = (CLASS_UNPUSHED, CLASS_PUSHED_NO_PR)
ALL_CLASSES = (*BRANCH_CLASSES, CLASS_DIRTY)

# Display bound for one rendered identity. MEASURED on this install 2026-09-05:
# 211 local branches, longest name 45 chars (p95 36); longest worktree path 114,
# so the longest possible `@detached:<path>` identity is ~124. 160 clears every
# real value with headroom, and the value is NOT lost — the whole identity stays
# in `zero_drop_findings.branch` and comes back intact from `zero_drop_status`,
# which is also where you read the name to pass to `zero_drop_ack`. A bounded
# preview backed by an intact record is a selection; the key itself is never cut.
_RENDER_LIMIT = 160


def _bounded(text: str, limit: int) -> str:
    """Bound a DISPLAY string, announcing the omission rather than cutting mute."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}<+{len(text) - limit} chars omitted>"


def _render_identity(value: str | None) -> str:
    """One untrusted identity, safe to splice into the alert's prose."""
    return _bounded(_neutralise(value) or "", _RENDER_LIMIT)


logger = logging.getLogger(__name__)


def _zero_drop_root() -> Path:
    # genesis_home() honors GENESIS_HOME so a relocated install keeps its lock
    # and last-run state together, and every reader resolves the same directory.
    return genesis_home() / "zero_drop"


def last_run_path() -> Path:
    return _zero_drop_root() / LAST_RUN_FILENAME


def _now() -> str:
    return datetime.now(UTC).isoformat()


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


# The shape the record WRITER emits (see the `record` dict at the end of
# `_run_locked`). Validating the container alone is not enough: callers do not
# just read these values, they call methods on them, so a field of the wrong
# type is a crash rather than a smaller answer. Two measured instances, which is
# why this is a table and not another `isinstance` at a use site:
#
#   * `zero_drop_tools.py` calls `.items()` on `degraded` — a list or a string
#     raises AttributeError out of a read-only status tool.
#   * `_within_minutes` catches only ValueError, but `fromisoformat` raises
#     TypeError on every non-string, and it runs as the FIRST statement of
#     `_run_locked` — so a malformed record kills the whole sweep before it does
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
    # #4017: how long each degraded key has persisted, and where the capped
    # probe loops stopped, so the next sweep resumes instead of re-starving
    # the same tail. Nested shapes are validated at their use sites
    # (`_prior_cursor`, `_compute_degraded_since`); this table only pins the
    # container type, which is all it can pin for a dict-valued field.
    "degraded_since": dict,
    "probe_cursors": dict,
    # Established ancestry verdicts ("<tip>..<head>" -> bool), retained across
    # rotated sweeps so a proof from one sweep is not discarded merely because
    # the probe budget moved on. Nested values validated at the use site
    # (`_prior_ancestry_proofs`); only the container is pinned here.
    "ancestry_proofs": dict,
    # Whether those proofs were gathered from a SHALLOW history
    # ("true"/"false"/"unknown" — a string, because `_validate_last_run`
    # rejects bool for every field). A negative verdict is only a proof when
    # the history was complete; see `_prior_ancestry_proofs`. Validated at
    # the use site (`_ancestry_proofs_shallow`).
    "ancestry_proofs_shallow": str,
}

# Key under which a shape violation is recorded INTO `degraded`, so the board
# reads blind rather than clean.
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
        # bool is a subclass of int, so `isinstance(True, int)` passes and a
        # duration of `True` would be accepted as a number. No field here wants
        # a bool, so reject it everywhere rather than special-casing the two
        # numeric fields and having the next one added inherit the hole.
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
    # `degraded` may itself be the malformed field, so rebuild it rather than
    # assuming the survivor is a mapping.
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
    """Is *ts* less than *minutes* old? Anything unreadable answers False.

    Two failure shapes, and the second is the one that mattered. A non-string
    makes ``fromisoformat`` raise **TypeError**, not ValueError. And a
    syntactically valid but timezone-NAIVE timestamp parses cleanly, then
    raises TypeError on the aware-minus-naive subtraction — past the guard, in
    the arithmetic.

    That second shape was a permanent wedge. This is the SECOND statement of
    ``_run_locked`` and the run record is written at exactly ONE place, right
    at the end, so a raise here meant the offending record was never replaced:
    every later sweep read it, died at the same line, and wrote nothing. The
    board froze at whatever it last said and stayed there (Codex P2, PR #1794).

    A naive value is READ AS UTC rather than rejected, which is what every
    producer here means and what ``zero_drop_tools._freshness`` already does —
    a timestamp missing its offset is a legitimate reading, so a branch two
    minutes old should still debounce. Rejection is reserved for values that
    are not timestamps at all.

    The catch is necessary and NOT sufficient, and reading it as sufficient is
    the trap: returning False merely lets THIS sweep proceed to the write. Any
    other raise between here and that single write leaves the bad record in
    place, which is why ``_run`` also replaces the record on failure.
    """
    if not ts:
        return False
    try:
        then = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return False
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    age = (datetime.now(UTC) - then).total_seconds()
    # A NEGATIVE age is not "very recent", it is a broken record — a backwards
    # clock step, a restored snapshot, a hand repair. Read as recent it would
    # satisfy this test on every trigger until wall time caught up, which for a
    # year-ahead stamp means the detector never runs again (Codex P2, PR #1794).
    # Treated as not-recent, the sweep runs and REPLACES the record, so the
    # condition clears itself on the next boundary.
    if age < -FUTURE_SKEW_TOLERANCE.total_seconds():
        logger.warning("zero_drop last_run.json is dated %.0fs in the FUTURE", -age)
        return False
    return age < minutes * 60


DEFAULT_BASE_REF = "origin/main"

# One GitHub round-trip. MEASURED 2026-09-05: the full 1651-PR listing returned
# in ~6s, so this is 5x headroom; the failure mode is a hung call sitting on the
# detector flock (the raw-subprocess carve-out in the timeout policy).
_GH_TIMEOUT_S = 60


def _gh_runner(repo_path: str):
    """A gh runner whose cwd is the repository being SWEPT.

    ``repo_pulse_gh``'s default runner pins cwd to ``genesis.env.repo_root()``,
    which is right for the pulse and wrong here the moment ``--repo-path``
    points elsewhere: the branches would come from one repository and the PR
    history from another, and every branch would read "no PR". Binding the
    runner to the same path keeps the two halves of the join talking about the
    same repo.
    """

    async def _run(argv: list[str]) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=repo_path,
                # Same reason as the git runner: `cwd` is how this runner binds
                # gh to the repository being swept, and an inherited GIT_DIR
                # overrides it — so the PR history could come from a different
                # repository than the branches, which reads as "no PR" on every
                # branch and turns the whole board into false positives.
                env=scrubbed_git_env(),
            )
        except Exception as exc:
            return 127, "", f"gh spawn failed: {exc}"
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=_GH_TIMEOUT_S)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, "", f"gh call timed out after {_GH_TIMEOUT_S}s"
        return (
            proc.returncode or 0,
            stdout.decode(errors="replace"),
            stderr.decode(errors="replace"),
        )

    return _run


def _worktree_budget_s(cfg: dict) -> float:
    """Wall-clock ceiling for the worktree leg, DERIVED from the debounce.

    The per-call timeout bounds ONE status call; nothing bounded how many could
    hang. With ~161 worktrees at 30s each, a stalled mount turns a 12-second
    sweep into an 80-minute one — and the exclusive `detector.lock` is held for
    the whole of it, so every session boundary and the daily hygiene floor get
    `lock_busy` and exit. That is an indefinite silent outage of the subsystem,
    indistinguishable from ordinary debounce.

    So the budget comes from the debounce interval rather than a chosen number:
    a sweep must finish well inside its own window, or sweeps serialize and
    starve each other. A quarter of the interval is 15 minutes at the default,
    which is ~70x the MEASURED 12.3s over 161 worktrees — it cannot cut a
    healthy sweep, and it bounds a sick one to a fraction of its window.
    """
    return knob_int(cfg, "min_interval_minutes") * 60 / 4


def _prior_cursor(prior: dict, kind: str) -> str | None:
    """Where a capped probe loop stopped last run, or None to start at the top.

    ``probe_cursors`` is the run record's own dict, read back unvalidated beyond
    its container (``_LAST_RUN_SHAPE``), so every value is type-checked here:
    anything that is not a plain string — a hand-edited number, a list — reads
    as "no cursor", which restarts probing at the first candidate. Restarting
    is the safe failure: it can re-starve a tail for one run, it can never skip
    one or crash the sweep on a comparison against a non-string.
    """
    cursors = prior.get("probe_cursors")
    if not isinstance(cursors, dict):
        return None
    value = cursors.get(kind)
    return value if isinstance(value, str) and value else None


def _rotate_from(items: list, cursor: str | None, *, key) -> list:
    """*items* rotated to start AT *cursor*, wrapping at the end.

    The cursor is the first item the previous sweep did NOT reach (see
    ``next_probe_cursor``), so resuming means starting at it, not after it:
    "first item whose key is at least the cursor" both lands exactly on a
    surviving cursor item and, if that item was deleted between sweeps,
    resumes at its successor instead of restarting. A cursor past the last
    item wraps to the head, which is what makes a full cycle of
    probed-but-unfinished loops come back around instead of sticking forever.
    PRECONDITION: *items* are sorted by *key*. The push candidates come from
    ``for-each-ref`` (refname order), and the ancestry pairs are sorted by
    their ``"<tip>..<head>"`` key explicitly before rotating — collecting them
    in branch/PR iteration order and rotating that would probe the same
    prefix every sweep, because that order is unrelated to the cursor's.
    """
    if not cursor or len(items) < 2:
        return list(items)
    for idx, item in enumerate(items):
        if isinstance(key(item), str) and key(item) >= cursor:
            return [*items[idx:], *items[:idx]] if idx else list(items)
    return list(items)


def _valid_degraded_entry(entry: object) -> dict | None:
    """A normalized ``{since, consecutive_runs}`` entry, or None if unusable.

    The prior record is untrusted beyond its container (see
    ``_compute_degraded_since``), so this is the ONE validation both the
    normal carry and the across-failure preservation go through — two copies
    of the shape check would drift on exactly the malformed-record cases this
    subsystem exists to survive. Bool is rejected for the count: ``True`` is
    an ``int`` that is not a count.
    """
    if not isinstance(entry, dict):
        return None
    since = entry.get("since")
    runs = entry.get("consecutive_runs")
    if (
        isinstance(since, str)
        and since
        and isinstance(runs, int)
        and not isinstance(runs, bool)
        and runs >= 1
    ):
        return {"since": since, "consecutive_runs": runs}
    return None


def _ancestry_proofs_shallow(prior: dict) -> str:
    """The persisted shallow provenance: ``"true"``/``"false"``/``"unknown"``.

    Anything else — a missing field (a record written before provenance
    existed), a hand-edited value — reads as ``"unknown"``, which the caller
    treats as shallow for negative verdicts: re-probing a negative costs one
    probe, while trusting a shallow one can suppress coverage forever.
    """
    value = prior.get("ancestry_proofs_shallow")
    return value if value in ("true", "false", "unknown") else "unknown"


def _prior_ancestry_proofs(prior: dict) -> dict[str, bool]:
    """Established ancestry verdicts carried from the prior run record.

    Only a real ``bool`` value survives: ``None`` (unanswerable last time)
    must be re-probed, because the missing object may have been fetched
    since, and a non-bool (a hand-edited ``1``/``"yes"``) is not a verdict
    anyone measured. Keyed by both full SHAs (``"<tip>..<head>"``), which are
    immutable, so a definitive verdict for a pair can never go stale — it can
    only become irrelevant when the pair itself disappears, and the caller
    prunes to pairs present in the current sweep.

    **Negatives additionally need complete-history provenance.** In a shallow
    clone, ``merge-base --is-ancestor`` answers ``False`` when the connecting
    history is past the shallow cut even though both SHAs are present, and
    ``--unshallow`` flips the same pair to ``True`` with neither SHA moving
    (Codex P2, PR #5625). A cached shallow negative therefore re-used
    forever after the fetch that would have corrected it. So a ``False``
    survives only when the record proves the history was complete
    (``ancestry_proofs_shallow == "false"``); legacy records carry no
    provenance and their negatives are re-probed once. Positives need no
    guard — a path reachable in a shallow history is reachable in full.
    """
    proofs = prior.get("ancestry_proofs")
    if not isinstance(proofs, dict):
        return {}
    proven_complete = _ancestry_proofs_shallow(prior) == "false"
    return {
        key: value
        for key, value in proofs.items()
        if isinstance(key, str)
        and ".." in key
        and isinstance(value, bool)
        and (value or proven_complete)
    }


def _preserved_degraded_since(prior: dict) -> dict:
    """Per-leg clocks carried UNCHANGED across a failed, unobserved sweep.

    A failed sweep measured nothing about any leg, so it must neither
    increment a leg's ``consecutive_runs`` nor drop it: dropping it is what
    made a chronic leg read as newly degraded (run count 1) on the next
    sweep, erasing the chronic-versus-one-off evidence, and incrementing
    would claim a measurement that never happened. The preserved entries
    therefore keep their exact ``since``/count; ``_compute_degraded_since``
    bridges over the failed record (its ``status`` is ``failed``) on the next
    MEASURED run, and a leg measured healthy there drops out — cleared only
    by an actual healthy measurement, as it should be.

    ``sweep_failed`` itself is excluded: that clock is owned by
    ``_compute_degraded_since`` over the failure record's own degraded set,
    so consecutive failures increment it normally. A key degraded in the
    prior record but without a valid entry inherits the prior
    ``computed_at`` with count 1, mirroring ``_compute_degraded_since``'s
    pre-field migration, rather than being dropped silently.
    """
    prior_since = prior.get("degraded_since")
    prior_since = prior_since if isinstance(prior_since, dict) else {}
    prior_degraded = prior.get("degraded")
    prior_degraded = prior_degraded if isinstance(prior_degraded, dict) else {}
    prior_computed = prior.get("computed_at")
    out: dict[str, dict] = {}
    for key in [*prior_since, *prior_degraded]:
        if key == "sweep_failed" or key in out:
            continue
        entry = _valid_degraded_entry(prior_since.get(key))
        if entry is not None:
            out[key] = entry
        elif key in prior_degraded and isinstance(prior_computed, str) and prior_computed:
            out[key] = {"since": prior_computed, "consecutive_runs": 1}
    return out


def _compute_degraded_since(prior: dict, degraded: dict, now_iso: str) -> dict:
    """Per-key persistence: when each currently-degraded key first appeared,
    and for how many consecutive sweeps.

    #4017 measured 191 sweeps in which *every* recent run was degraded, with
    ``worktrees`` unreadable in 136 and ``branches_unmeasured`` in 59 — and the
    run record offered no way to tell a chronic leg from a one-off, so the
    blindness alarm, correct every time, became noise. This is the record of
    that distinction: a key present in the prior run's ``degraded`` carries its
    ``since`` forward and increments its run count; a key that clears drops
    out; a new key starts at this run.

    The prior record is untrusted input (``read_last_run`` validates field
    containers, not nested shapes), so an entry that is not exactly
    ``{since: str, consecutive_runs: int}`` — bool included, since ``True`` is
    an ``int`` that is not a count — starts fresh at this run rather than
    being trusted or crashing on. For a record written before this field
    existed, a still-degraded key inherits the prior ``computed_at`` as its
    ``since`` (the earliest moment it is known to have persisted) with a run
    count of 1: an understatement on the upgrade run only, never a crash and
    never a fresh ``since`` that hides a fault already present.

    A FAILED prior record bridges: it measured nothing, so a leg preserved
    across it (see ``_preserved_degraded_since``) carries its clock even
    though the failed record's ``degraded`` holds only ``sweep_failed``. The
    alternative — requiring the key in the failed record's ``degraded`` —
    drops every chronic clock at the first crash. Bridging is scoped to
    ``status == "failed"`` precisely so a leg measured healthy in between
    still restarts: only an unobserved run may pass a clock through.
    """
    prior_since = prior.get("degraded_since")
    prior_since = prior_since if isinstance(prior_since, dict) else {}
    prior_degraded = prior.get("degraded")
    prior_degraded = prior_degraded if isinstance(prior_degraded, dict) else {}
    prior_computed = prior.get("computed_at")
    prior_failed = prior.get("status") == "failed"
    out: dict[str, dict] = {}
    for key in degraded:
        was_present = key in prior_degraded or (prior_failed and key in prior_since)
        entry = _valid_degraded_entry(prior_since.get(key))
        if was_present and entry is not None:
            out[key] = {
                "since": entry["since"],
                "consecutive_runs": entry["consecutive_runs"] + 1,
            }
        elif was_present and isinstance(prior_computed, str) and prior_computed:
            out[key] = {"since": prior_computed, "consecutive_runs": 1}
        else:
            out[key] = {"since": now_iso, "consecutive_runs": 1}
    return out


def _persistence_text(degraded: dict, degraded_since: dict | None) -> str:
    """One bounded sentence for the blindness alert: key, age, run count.

    Only integers derived here reach the text — never the stored ``since``
    string, which comes back out of a file anything could have written into
    it. The alert's content hash quantises digits, so an age that ticks up
    every sweep rewrites the standing row in place instead of minting a new
    high-priority row per sweep.
    """
    if not degraded_since:
        return ""
    parts: list[str] = []
    now = datetime.now(UTC)
    for key in sorted(degraded):
        entry = degraded_since.get(key)
        if not isinstance(entry, dict):
            continue
        runs = entry.get("consecutive_runs")
        if not isinstance(runs, int) or isinstance(runs, bool) or runs < 1:
            continue
        since = entry.get("since")
        age_text = "under an hour"
        if isinstance(since, str):
            try:
                parsed = datetime.fromisoformat(since)
            except ValueError:
                parsed = None
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                age_s = (now - parsed).total_seconds()
                if age_s >= 3600:
                    age_text = f"{int(age_s // 3600)}h"
                elif age_s >= 60:
                    age_text = f"{int(age_s // 60)}m"
        parts.append(f"{key} for {age_text} over {runs} consecutive run(s)")
    if not parts:
        return ""
    return "Persistence: " + "; ".join(parts) + ". "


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


async def _resolve_push_states(
    repo_path: str,
    branches: list[dict],
    heads: dict,
    budget: int,
    deadline: float | None = None,
    resume_from: str | None = None,
) -> dict:
    """Classify each local branch against the remote ref of the same name.

    Returns ``{"push_states", "local_only", "next_probe_cursor", "probes_used",
    "probe_elapsed_s"}``. Pure SHA comparison for the common cases, so the git
    calls below run ONLY for a branch whose tip differs from its remote tip —
    MEASURED 2026-09-06: 6 of 221 refs on this install, at most 2 calls each.

    A differing tip is not yet evidence of stranded work. The local branch may
    simply be BEHIND one that someone else pushed, which is why ancestry is
    tested rather than assumed, and why a branch whose only local-only commits
    are merges is treated as behind: merges of the base branch carry no work
    that exists nowhere else, and flagging them would bury the real signal.

    ``budget`` caps the probing for the same reason its sibling
    ``_resolve_merge_ancestry`` does, and its absence here was an inconsistency
    a security review caught: the sweep holds a GLOBAL flock, so an unbounded
    loop of 30-second-timeout git calls would starve every later sweep — the
    exact failure the per-call timeouts are written to prevent, reintroduced at
    the loop level. A branch past the cap is ``PUSH_UNKNOWN``, which the
    classifier HOLDS: neither reported nor resolved, and counted in
    ``push_unknown`` so the ceiling is visible rather than silent.

    **The cap used to starve the same tail forever (#4017).** Candidates were
    probed in enumeration order from the top every sweep, so when more than
    ``budget`` branches differed from their remote tips, the first ``budget``
    resolved and the identical 1-21 refs past the cap stayed ``push_unknown``
    in run after run (59 of 191 measured sweeps) — held, degraded, never
    measured, indistinguishable from slow progress. ``resume_from`` rotates
    the candidate list to resume where the last sweep stopped (persisted as
    ``probe_cursors.push`` in the run record), and ``next_probe_cursor`` is
    the first candidate this run did NOT reach, or None when every candidate
    was probed and the next sweep may start again at the top. Rotation alone
    bounds the wait: with a stable candidate set every ref is probed at least
    once per ``ceil(candidates / budget)`` sweeps, whatever the per-probe cost
    — which is also why this does not need a budget sized from a measured
    per-probe cost to eventually resolve. The elapsed time is still published
    (``probe_elapsed_s``) so that sizing question stays answerable from the
    record. A candidate probed but unanswerable (missing object) still counts
    as probed and advances the cursor: resume is about reaching a branch, not
    about its verdict.
    """
    push_states: dict[str, str] = {}
    local_only: dict[str, int] = {}
    remote_shas = set(heads.values())
    candidates: list[tuple[str, str, str]] = []
    for row in branches:
        branch, tip = row.get("branch"), row.get("tip_sha")
        remote_tip = heads.get(branch)
        if remote_tip is None:
            # The name misses — but a NAME is not an identity here either, and
            # `heads` carries the SHAs already. A branch renamed locally, or one
            # created to review somebody's PR under a name of your own, has its
            # tip on the server under a DIFFERENT ref name; reading that as
            # ABSENT assigns `unpushed_branch`, whose documented meaning is
            # "these commits exist only here". That statement is false, and the
            # class is part of the finding's identity, so the row forks if the
            # name ever realigns. An exact SHA match settles it with no name and
            # no probe.
            push_states[branch] = PUSH_EXACT if tip in remote_shas else PUSH_ABSENT
            continue
        if remote_tip == tip:
            push_states[branch] = PUSH_EXACT
            continue
        candidates.append((branch, tip, remote_tip))

    rotated = _rotate_from(candidates, resume_from, key=lambda c: c[0])
    probes = 0
    next_cursor: str | None = None
    probe_started = time.monotonic()
    for idx, (branch, tip, remote_tip) in enumerate(rotated):
        if probes >= budget or (deadline is not None and time.monotonic() > deadline):
            # A probe COUNT is not a wall clock, and the difference is the whole
            # of this guard. Each unit here can run `is_ancestor` plus the two
            # subprocesses inside `count_unique_work_commits`, every one with a
            # 30s timeout — so the count cap alone permits ~40 minutes under the
            # exclusive detector.lock, against a 60-minute debounce. The
            # WORKTREE leg was given a derived wall-clock budget for exactly
            # this reason and the branch legs were not (cross-model review).
            # While the lock is held every session-boundary spawn exits
            # `lock_busy` silently — no record, no heartbeat — so a sick sweep
            # starves its successors invisibly, which is the failure the
            # worktree budget's own docstring describes.
            #
            # The cursor stops HERE, at the first unreached candidate, so the
            # next sweep resumes at exactly this branch instead of re-probing
            # the head of the list and starving this tail again.
            next_cursor = branch
            for pending_branch, _tip, _remote in rotated[idx:]:
                push_states[pending_branch] = PUSH_UNKNOWN
            break
        probes += 1
        if await is_ancestor(repo_path, tip, remote_tip) is True:
            # Every local commit is reachable from the remote tip: nothing here
            # exists only on this machine, even though the SHAs differ.
            push_states[branch] = PUSH_BEHIND
            continue
        count = await count_unique_work_commits(repo_path, remote_tip, tip)
        if count is None:
            push_states[branch] = PUSH_UNKNOWN
        elif count == 0:
            push_states[branch] = PUSH_BEHIND
        else:
            push_states[branch] = PUSH_DIVERGED
            local_only[branch] = count
    return {
        "push_states": push_states,
        "local_only": local_only,
        "next_probe_cursor": next_cursor,
        "probes_used": probes,
        "probe_elapsed_s": round(time.monotonic() - probe_started, 3),
    }


async def _resolve_merge_ancestry(
    repo_path: str,
    branches: list[dict],
    index: PrIndex,
    budget: int,
    deadline: float | None = None,
    resume_from: str | None = None,
    cursor_out: dict | None = None,
    prior_proofs: dict | None = None,
) -> dict:
    """Test each local tip against the head SHA its merged/closed PRs recorded.

    Returns ``{"<tip>..<head>": True|False|None}``. Only pairs where the two
    SHAs actually DIFFER are tested — an equal pair is proof on its own and the
    classifier short-circuits it without any I/O.

    ``budget`` caps the number of pairs so a repository with a long tail of
    unfetched merge heads cannot turn a ~15s sweep into a long one. Pairs past
    the cap are simply absent from the map, which the classifier reads as
    unanswerable and FLAGS — the cap can therefore add findings, never remove
    them, so exceeding it is loud rather than silent. MEASURED 2026-09-06: 4
    pairs needed on this install against a default cap of 40.

    Pairs are probed rotated by ``resume_from`` (the pair key the previous
    sweep stopped at), for the same starvation reason ``_resolve_push_states``
    documents: from the top every run, the same tail pairs would stay
    unconfirmable — and flagged — forever. The first unreached pair key is
    written to ``cursor_out["next_cursor"]`` when a sink is given, keeping the
    return shape the classifier consumes unchanged; None there means every
    pair was probed and the next sweep starts at the top again.

    Pairs are SORTED by their ``"<tip>..<head>"`` key before rotating.
    Collection order is branch/PR iteration order, which is unrelated to the
    cursor's lexicographic order: with tip order ``f…``, ``1…``, ``2…`` and
    budget 1, an unsorted rotation finds the first key ``>=`` the saved
    ``1…`` complement at the head of the list every sweep and re-probes
    ``f…`` forever, never reaching the tail the cursor exists to reach.

    ``prior_proofs`` (see ``_prior_ancestry_proofs``) reuses definitive
    verdicts established by earlier sweeps for pairs still present: ancestry
    between two immutable SHAs cannot change, so re-probing it would only
    burn budget — and, once the cursor rotates past it, discarding it made
    a branch proven covered read as unconfirmable and flagged on the next
    sweep, reopening and resolving findings with no work changing. Seeded
    pairs do not consume this sweep's probe budget, and only pairs in the
    CURRENT candidate set are seeded, which prunes proofs for pairs that no
    longer exist. ``None`` verdicts are never seeded: the object may have
    been fetched since, so they are re-probed. Nor are negatives the caller
    cannot vouch for: ``_prior_ancestry_proofs`` drops a cached ``False``
    unless its record proves the history was complete, because a shallow
    ``False`` can flip to ``True`` after ``--unshallow`` with neither SHA
    moving (Codex P2, PR #5625) — such pairs reach this function unseeded
    and are re-probed here.
    """
    pairs: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for row in branches:
        tip = row.get("tip_sha")
        if not tip:
            continue
        for pr in index.for_branch(row.get("branch"), tip):
            if (pr.get("state") or "").upper() not in ("MERGED", "CLOSED"):
                continue
            head = pr.get("headRefOid")
            if not head or head == tip:
                continue
            key = f"{tip}..{head}"
            if key in seen:
                continue
            seen.add(key)
            pairs.append((key, tip, head))

    pairs.sort(key=lambda p: p[0])
    ancestry: dict[str, bool | None] = {}
    if isinstance(prior_proofs, dict):
        for key, _tip, _head in pairs:
            verdict = prior_proofs.get(key)
            if isinstance(verdict, bool):
                ancestry[key] = verdict
    probes = 0
    next_cursor: str | None = None
    for key, tip, head in _rotate_from(pairs, resume_from, key=lambda p: p[0]):
        if key in ancestry:
            continue  # established proof reused; costs no probe this sweep
        if probes >= budget or (deadline is not None and time.monotonic() > deadline):
            # Same wall clock as its sibling above. Pairs past either cap are
            # simply absent from the map, which the classifier reads as
            # unanswerable and FLAGS — so the ceiling can add findings, never
            # remove them. The cursor stops at this pair so the next sweep
            # resumes here rather than re-testing the head of the list.
            next_cursor = key
            break
        probes += 1
        ancestry[key] = await is_ancestor(repo_path, tip, head)
    if cursor_out is not None:
        cursor_out["next_cursor"] = next_cursor
        cursor_out["probes_used"] = probes
    return ancestry


async def _resolve_base_ref(root: str, runner=None) -> str | None:
    """The ref every branch's ahead-count is measured against, or None.

    Read LOCALLY from ``refs/remotes/origin/HEAD`` (no network) so a fork whose
    default branch is not ``main`` measures against its own.

    Returns None on failure rather than the fallback itself: a wrong base
    inflates every ahead-count, so the caller has to be able to SAY it guessed
    — and it cannot, if "resolved to origin/main" and "fell back to
    origin/main" arrive as the same string. The first version of this returned
    the fallback, so every healthy run on a main-branch repo filed a fallback
    note that had not happened.
    """
    from genesis.session_awareness.zero_drop_git import REF_SWEEP_TIMEOUT_S, default_runner

    run = runner or default_runner
    rc, out, _err = await run(
        ["git", "-C", root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
        REF_SWEEP_TIMEOUT_S,
    )
    name = out.strip()
    return name if rc == 0 and name else None


# The reaper's ARCHIVE ANCHOR, as written by `scripts/worktree_lifecycle.py`
# (`_trash_worktree` and the failed-recovery relock in `_restore_from_dir`):
#     archived by the reaper -> <entry>; recover with --recover
# The writer is a stdlib-only script that cannot import this package, so the
# prefix is restated here and a contract test drives the REAL writer into this
# reader rather than trusting the two spellings to stay aligned.
REAPER_ARCHIVE_LOCK_PREFIX = "archived by the reaper -> "
REAPER_ARCHIVE_LOCK_SUFFIXES = (
    "; recover with --recover",
    "; recovery did not complete, still recoverable with --recover",
)
REAPER_ARCHIVE_SUFFIX = ".tar.gz"


def _default_trash_dir() -> Path:
    """The reaper's trash directory, resolved EXACTLY as the writer resolves it
    (`Path.home()`, not `genesis_home()`). Two resolutions could disagree under
    GENESIS_HOME, and a reader looking in the wrong place would hold every
    archived worktree again — safe, but the defect this exists to fix."""
    return Path.home() / ".genesis" / "worktree-trash"


def _is_reaper_archive(wt: dict, trash_dir: Path) -> bool:
    """True ONLY on positive evidence that this registration is a reaper archive.

    The sweep HOLDS a worktree it cannot read, deliberately: `prunable`, and a
    failing `status`, are byte-identical between a DELETED directory and an
    UNREACHABLE one (a moved-aside directory, an unmounted volume), and resolving
    would destroy the acknowledgement of work that still exists. None of that
    changes here. What changes is that ONE kind of missing directory can now be
    told apart by evidence an unreachable volume cannot produce: the reaper's
    own lock AND the verified tarball it names, together.

    All four must hold, and every failure answers False — which keeps HOLDING:
      * the lock reason is EXACTLY the reaper's archive marker: its prefix and
        one of its known suffixes (a prefix-only match, cut at the first
        ``;``, would read an entry named ``a;b`` as ``a``);
      * the named entry is a single plain path component (the reason is text
        anybody can write, so it may not steer the lookup outside the trash);
      * ``<trash>/<entry>.tar.gz`` is a regular file (the reason names the entry
        WITHOUT the extension — comparing verbatim reports every archive missing);
      * the worktree path itself is ABSENT. A present directory is observed
        normally: a lock does not make live, readable work disappear.

    Legacy UNCOMPRESSED trash directories are not accepted: the spec names the
    tarball, and a directory is also exactly what a moved-aside tree looks like.
    """
    reason = wt.get("locked")
    if not isinstance(reason, str) or not reason.startswith(REAPER_ARCHIVE_LOCK_PREFIX):
        return False
    rest = reason[len(REAPER_ARCHIVE_LOCK_PREFIX) :]
    entry = next(
        (rest[: -len(sfx)] for sfx in REAPER_ARCHIVE_LOCK_SUFFIXES if rest.endswith(sfx)),
        "",
    )
    if not entry or entry in (".", "..") or "/" in entry or "\0" in entry:
        return False
    path = wt.get("path")
    if not path:
        return False
    try:
        archive = trash_dir / f"{entry}{REAPER_ARCHIVE_SUFFIX}"
        if not archive.is_file():
            return False
        if not _path_absent(path):
            return False
    except (OSError, ValueError):
        return False
    return True


def _path_absent(path: str) -> bool:
    """True ONLY when ``lstat`` says the path does not exist.

    ``os.path.lexists`` answers False for EVERY ``OSError``, so an EACCES or EIO
    on a present tree would read as "gone" and resolve a finding the sweep must
    hold. Here any error other than ENOENT/ENOTDIR means "could not tell", which
    keeps holding.
    """
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


async def _observe_worktrees(
    root: str,
    *,
    runner=None,
    budget_s: float | None = None,
    trash_dir: Path | None = None,
) -> dict:
    """Per-worktree dirty state + the newest mtime among the dirty paths.

    Sequential by design. MEASURED 2026-09-05: 161 worktrees in 12.3s with 0
    errors — irrelevant for a detached process on a 60-minute debounce, and
    concurrency here would buy ~9s at the cost of a new failure mode (fd
    pressure, scheduling) on a swapless box.

    Returns ``{"observations", "errors", "held", "prunable", "archived",
    "unvisited", "total", "slowest_status_s", "untracked_unchecked"}``.
    ``slowest_status_s`` is the per-tree status cost #4017 asked to measure on
    the largest trees (the maximum, published in the run record's worktree
    meta; a path is deliberately not published beside it — the duration is the
    measurement, the path is just a path). ``untracked_unchecked`` counts
    trees reported from the tracked-only fast form because their slow form
    was skipped or failed: known dirty, untracked detail unknown.
    ``archived`` counts registrations PROVEN to be reaper archives (see
    ``_is_reaper_archive``); those are neither observed nor held, so their
    findings resolve. The two kinds of "not observed" are kept apart
    deliberately:

    - **prunable** — the worktree's directory is gone and only the
      registration survives (MEASURED on git 2.43). That is not a failed read,
      it is an absent worktree, and an absent directory holds no uncommitted
      work. Skipped and counted.
    - **unreadable** — the status call failed for any other reason (permission,
      a stalled mount). That worktree's identity is QUARANTINED into ``held``
      so the reconciler leaves its finding exactly as it is. The class still
      reconciles everything it DID read: freezing all 161 worktrees because one
      was unreadable is a self-inflicted blind spot, and on this install the
      margin for that was a single worktree.

    Mtime caveat, stated because it decides a fail direction: git reports an
    untracked DIRECTORY as one entry (``?? dir/``), and a directory's mtime
    does not move when a file inside it is edited. So active work inside a
    long-untracked tree can read as old — which FLAGS it. That is the safe
    direction for a detector; the unsafe one would be reading it as new and
    dropping the finding.
    """
    listing = await list_worktrees(root, runner=runner)
    if "error" in listing:
        # The enumeration itself failed — there is no per-item granularity to
        # fall back to, so the whole class freezes.
        return {
            "observations": [],
            "errors": [str(listing["error"])],
            "held": None,
            "prunable": 0,
            "archived": 0,
            "unvisited": 0,
            "slowest_status_s": 0.0,
            "untracked_unchecked": 0,
        }

    trash = trash_dir if trash_dir is not None else _default_trash_dir()
    observations: list[dict] = []
    errors: list[str] = []
    held: set[str] = set()
    prunable = 0
    archived = 0
    unvisited = 0
    slowest_status_s = 0.0
    untracked_unchecked = 0
    deadline = time.monotonic() + budget_s if budget_s else None
    for wt in listing["worktrees"]:
        if _is_reaper_archive(wt, trash):
            # RESOLVED, not held — and only here. The reaper's lock CLEARS the
            # `prunable` marker (MEASURED on git 2.43), so before this check an
            # archived registration fell through to `status`, failed rc=128 and
            # was held as "unreadable" forever: 176 of 337 on one install. The
            # archive holds the tree (uncommitted changes included, as a saved
            # patch), so there is no stranded work left at this path to report.
            # Everything that is not PROVABLY an archive keeps the holds below.
            archived += 1
            continue
        if wt.get("prunable"):
            # HELD, not resolved. The old reasoning was "a directory that does
            # not exist holds no uncommitted work", which is true of DELETION
            # and false of UNREACHABILITY — an unmounted network or removable
            # volume, or a directory renamed aside, produces the byte-identical
            # `prunable gitdir file points to non-existent location`.
            # DEMONSTRATED on git 2.43 by the cross-model reviewer: add a
            # worktree, move its directory away, and `worktree list` marks it
            # prunable; move it back and it is normal again with the
            # uncommitted file intact.
            #
            # The asymmetry is what settles it: this module ALREADY holds a
            # worktree whose `status` call fails (rc=128 below), which is the
            # same underlying condition reached through a different door — the
            # prunable shortcut just fires before status is ever attempted. So
            # one unreachable path was held and the other resolved, destroying
            # the ack and the recurrence count of work that still exists.
            # Holding costs a stale row until the path really goes; resolving
            # costs the acknowledgement, permanently.
            prunable += 1
            held.add(worktree_identity(wt))
            continue
        if deadline is not None and time.monotonic() > deadline:
            # Out of budget. Everything not yet visited is HELD, exactly like an
            # unreadable one: we did not look, so we may not resolve it.
            unvisited += 1
            held.add(worktree_identity(wt))
            continue
        status_started = time.monotonic()
        status = await worktree_status(wt["path"], runner=runner)
        status_s = time.monotonic() - status_started
        if status_s > slowest_status_s:
            slowest_status_s = status_s
        if status.get("untracked_checked") is False:
            untracked_unchecked += 1
        if "error" in status:
            errors.append(f"{wt['path']}: {status['error']}")
            held.add(worktree_identity(wt))
            continue
        entries = status["entries"]
        newest = None
        for _xy, rel in entries:
            try:
                # lstat, not stat: a dirty entry may be (or traverse) a symlink,
                # and following it would date this worktree's work by a file
                # outside it — and disclose that file's mtime into a finding.
                mtime = datetime.fromtimestamp(
                    os.lstat(os.path.join(wt["path"], rel)).st_mtime, UTC
                )
            except (OSError, ValueError, OverflowError):
                # OSError is the deleted path. ValueError/OverflowError are
                # `datetime.fromtimestamp` on an absurd st_mtime — a corrupted
                # or remote filesystem can report a year past 9999 — and that
                # one escapes the leg, kills the whole sweep through the outer
                # handler, and recurs on every trigger until somebody finds the
                # file (cross-model review). Loud rather than silent, since the
                # failure record makes the run read blind, but a single bad
                # inode should not stop the detector.
                continue  # no usable mtime; other entries still date this worktree
            if newest is None or mtime > newest:
                newest = mtime
        observation = {**wt, "entries": entries, "newest_mtime": newest}
        if status.get("untracked_checked") is False:
            # Propagated so the classifier can persist it into the finding's
            # details: a reader must tell a complete dirty list from a
            # tracked-only one, where `untracked_files: 0` is unmeasured.
            observation["untracked_checked"] = False
        observations.append(observation)
    return {
        "observations": observations,
        "errors": errors,
        "held": held,
        "prunable": prunable,
        "archived": archived,
        "unvisited": unvisited,
        "slowest_status_s": round(slowest_status_s, 3),
        "untracked_unchecked": untracked_unchecked,
        # The REAL denominator. `len(observations)` is not it: four cases
        # `continue` before a worktree is ever appended (archived, prunable,
        # over-budget, unreadable), so a count derived downstream from the observations
        # silently excludes exactly the worktrees a blindness report is about.
        # A wrong denominator on the alarm that says "I could not see
        # everything" is the one place this subsystem's every-count-with-its-
        # denominator discipline must not fail.
        "total": len(listing["worktrees"]),
    }


async def _retry_on_lock(db, fn, *, label: str):
    """Run ``fn()`` (one whole write unit) up to 3 times on a SQLite lock error.

    Whole-unit, not per-statement: ``SerializedConnection._retry_locked``
    retries one statement, which cannot help a unit whose own transaction has
    to start over. Each unit here (a class reconcile, the blind alert) is safe
    to run again from the top — the class reconcile rolls itself back on
    failure, and the alert writes are dedup-keyed and commit per step.

    Returns ``(result, attempts, elapsed_ms, lock_exc)``; ``lock_exc`` is the
    last lock error when every attempt lost, else None. A non-lock error
    propagates at once, exactly as it did before this helper existed. Every
    lost attempt is logged WITH its SQLite error name and timing, so a retry
    that eventually succeeds still leaves the evidence of contention: without
    that, "no failures" after deploy would be indistinguishable from "no
    contention", and the fix's own falsifier could never fire.
    """
    # Private names, imported deliberately: the delays and jitter are the
    # tuned values the connection layer documents for exactly this convoy
    # case, `_async_sleep` is its declared test seam, and `_is_lock_error` is
    # the one lock predicate. Copying them would let the two drift.
    from genesis.db import connection as dbconn

    delays = dbconn._WRITE_RETRY_DELAYS[:2]
    started = time.monotonic()
    last: Exception | None = None
    for attempt in range(1, len(delays) + 2):
        try:
            result = await fn()
            return result, attempt, round((time.monotonic() - started) * 1000), None
        except Exception as exc:
            if not dbconn._is_lock_error(exc):
                raise
            last = exc
            elapsed_ms = round((time.monotonic() - started) * 1000)
            logger.warning(
                "zero_drop %s lost the DB lock (attempt %d/%d, %s, %d ms since start)",
                label,
                attempt,
                len(delays) + 1,
                getattr(exc, "sqlite_errorname", None) or "no error name",
                elapsed_ms,
            )
            if db.in_transaction:
                # A statement that loses the lock still leaves Python's implicit
                # BEGIN open (MEASURED: `in_transaction` is True after a failed
                # INSERT), and every unit here commits per step, so what is
                # pending is only the failed unit's own work. Discard it before
                # trying again; if even that fails, another attempt would nest
                # inside the leftovers, so stop and let the caller see the
                # state (`in_transaction` stays True).
                try:
                    await db.rollback()
                except Exception:
                    logger.error(
                        "zero_drop %s: rollback after a lost lock failed", label, exc_info=True
                    )
                    break
            if attempt <= len(delays):
                await dbconn._async_sleep(
                    delays[attempt - 1] * random.uniform(dbconn._JITTER_LOW, dbconn._JITTER_HIGH)
                )
    return None, attempt, round((time.monotonic() - started) * 1000), last


async def _lock_holder_evidence(db_path: Path | str, context: dict) -> dict:
    """Who held the writer slot when a unit gave up: written to the shared
    lock-holder snapshot directory (``db/lock_holders.py``, self-pruning),
    returned as ``{"snapshot", "writer_pids"}``. Never raises: losing the
    evidence must not lose the run that went looking for it."""
    from genesis.db import lock_holders

    if os.environ.get(lock_holders.DISABLE_ENV) == "1":
        return {"snapshot": "not captured (disabled)", "writer_pids": []}
    target = lock_holders.snapshot_path()
    try:
        snapshot = await asyncio.to_thread(
            lock_holders.capture_and_write, target, Path(db_path), context
        )
    except Exception:
        logger.warning("zero_drop lock-holder snapshot failed", exc_info=True)
        return {"snapshot": "not captured (failed)", "writer_pids": []}
    return {"snapshot": str(target), "writer_pids": snapshot.get("writer_pids", [])}


async def _record_lock_giveup(
    db_path: Path | str | None,
    *,
    label: str,
    exc: Exception,
    attempts: int,
    elapsed_ms: int,
    sink: dict | None,
) -> str:
    """A write unit gave up on the lock: say who held it, everywhere it is read.

    The holders go to the log and to ``sink`` (the run record's
    ``lock_evidence``), never into a ``degraded`` string: that string feeds the
    blindness alert's text and dedup hash, and a holder set that changes
    between runs would re-mint the alert for a fault that has not changed.
    Returns the SQLite error name for the caller's own message.
    """
    errname = getattr(exc, "sqlite_errorname", None) or "no error name"
    if db_path is None:
        evidence = {"snapshot": "not captured (no database path)", "writer_pids": []}
    else:
        evidence = await _lock_holder_evidence(
            db_path,
            {
                "source": "zero_drop_worker",
                "unit": label,
                "error": errname,
                "attempts": attempts,
                "elapsed_ms": elapsed_ms,
            },
        )
    logger.warning(
        "zero_drop %s gave up on the DB lock: %s after %d attempts, %d ms; "
        "writer_pids=%s; lock-holder snapshot: %s",
        label,
        errname,
        attempts,
        elapsed_ms,
        evidence["writer_pids"],
        evidence["snapshot"],
    )
    if sink is not None:
        sink[label] = {
            "error": errname,
            "attempts": attempts,
            "elapsed_ms": elapsed_ms,
            **evidence,
        }
    return errname


async def _emit_heartbeat(db, *, detail: str) -> None:
    """Durable liveness pulse so a DEAD detector is visible as dead.

    A detector that stops running answers "what fell through the cracks?" with
    a stale zero — the failure mode with no natural symptom. ``subsystem_stale``
    reads these rows (``events`` is the durable half of the heartbeat probe; the
    in-memory ring is only a freshness bonus an out-of-process worker cannot
    reach), and ``zero_drop`` is registered in ``HEARTBEAT_EXPECTED`` and in
    ``_NO_BOOT_PULSE_SUBSYSTEMS`` — a detached worker emits no bootstrap pulse,
    so without that membership a fresh boot would false-flag ``never_started``.
    """
    try:
        from genesis.db.crud import events as events_crud

        await events_crud.insert(
            db,
            subsystem=HEARTBEAT_SUBSYSTEM,
            severity="info",
            event_type="heartbeat",
            message=f"zero_drop sweep: {detail}",
        )
        await db.commit()
    except Exception:
        # A missing pulse degrades the health surface, never the sweep — but a
        # silent one turns "the detector died" into "the detector is fine".
        logger.warning("zero_drop heartbeat write failed", exc_info=True)


#: Every source whose open alert row describes a condition that persists until
#: the detector reads it gone. The morning report keeps counting these toward
#: Standing Items while they stay open (``confirm_delivery``).
PERSISTENT_ALERT_SOURCES = (ALERT_SOURCE, BLIND_SOURCE)


async def _keep_surfacing(
    db, *, source: str, created: str | None, content_hash: str, content: str, priority: str
) -> None:
    """Keep the alert's morning-report history across sweeps.

    Each alert is replaced by a NEW row whenever its text changes, and the
    report surfaces a row once. Without the carry, the replacement starts at
    count 0 with no ``surfaced_at``: it is shown as new again, and a fault that
    lasts weeks never reaches Standing Items. Called after the create and
    before the supersede, while the predecessor is still open. A critical row
    carries the count only, so a changed critical state still reaches the
    pager (``get_unsurfaced``).

    A dedup-skipped create (``created`` is None) re-confirmed the open row, so
    its TTL restarts and its text is rewritten to ``content`` (the blind
    alert's hash ignores digits, so its counts would otherwise stay as first
    written): a row that stays open while the fault persists is what
    lets the carry trust only OPEN predecessors. Both are logged on failure and
    never stop the supersede.
    """
    from genesis.db.crud import observations

    try:
        if created:
            await observations.carry_surfacing(
                db,
                source=source,
                type=ALERT_TYPE,
                to_id=created,
                carry_surfaced_at=priority != "critical",
            )
        else:
            await observations.refresh_open_expiry(
                db, source=source, type=ALERT_TYPE, content_hash=content_hash, content=content
            )
    except Exception:
        logger.warning("zero_drop surfacing carry-over failed (%s)", source, exc_info=True)


async def _maintain_alert(db, *, cfg: dict, findings: list[dict], total: int, coverage: str) -> str:
    """Keep exactly ONE observation describing the current board (or none).

    Clone of the follow-up watchdog's alert shape: an offender-set content hash
    so a CHANGED set supersedes rather than dedupes against the old text, and
    an auto-resolve when the board comes clean. ``max_listed`` caps the NAMES
    rendered inline, never the count — the total is always stated beside them,
    so the cap is a display selection with a denominator, not a silent trim.

    ``coverage`` names which classes this run actually swept. The count comes
    from the whole store, so a run that froze a class is reporting numbers it
    did not measure this time; saying so is the difference between a count and
    a claim.

    Order matters: CREATE first, then supersede everything except the new hash.
    The reverse (supersede, then create) leaves a window in which every prior
    alert is resolved and the replacement does not exist yet — and if the
    create then fails, that window is where the board stays until the next
    sweep an hour later: findings in the store, nothing on any surface.
    """
    import hashlib

    from genesis.db.crud import observations

    now_iso = _now()
    if not findings:
        try:
            await observations.resolve_by_source_and_type(
                db,
                source=ALERT_SOURCE,
                type=ALERT_TYPE,
                resolved_at=now_iso,
                resolution_notes="zero-drop board is clean",
            )
        except Exception:
            logger.warning("zero_drop alert resolve failed", exc_info=True)
            return "resolve_failed"
        return "resolved"

    offender_key = ",".join(sorted(f"{f['class']}:{f['branch']}" for f in findings))
    try:
        max_listed = knob_int(cfg, "max_listed")
        listed = findings[:max_listed]
        rows = " | ".join(
            f"{_render_identity(f['branch'])} · {f['class']}"
            + (f" · +{f['ahead_count']}" if f.get("ahead_count") else "")
            for f in listed
        )
        more = len(findings) - len(listed)
        escalated = sum(1 for f in findings if f.get("escalated"))
        content = (
            f"{total} stranded-work finding(s) open [{coverage}] ({escalated} escalated "
            f"past the recurrence threshold): work that exists but is in no pipeline. "
            f"Disposition each one — land it, or acknowledge it with a reason via "
            f"zero_drop_ack (the ack expires the moment the branch moves). A PR comment "
            f"or a plan-file bullet is not a disposition. Pass the EXACT branch value "
            f"from zero_drop_status: the names below are display-bounded and had the "
            f"row grammar defused, so they are not always the key. [{rows}"
            + (f" | (+{more} more of {total})]" if more else "]")
        )
        # Hash the TEXT, plus the full offender key. The hash existed to make a
        # changed board supersede the standing alert instead of deduping
        # against it, but it covered only the offender SET while the text also
        # carries the escalated count, each row's ahead count and the coverage
        # string — so escalation could advance, and the alert would still read
        # "0 escalated" until the 3-day TTL happened to re-mint it. Hashing the
        # rendered content closes that by construction: the two can no longer
        # drift, because there is nothing left to keep in sync. The offender
        # key is folded in as well because `max_listed` bounds what the text
        # names, and a change confined to the unlisted tail must still refresh.
        # PRIORITY is part of the identity, because it is part of what the row
        # publishes. Without it an operator who raises or lowers
        # `alert_priority` changes nothing: the text and hash are unchanged, so
        # `skip_if_duplicate` keeps the existing row at the old priority and the
        # supersede call deliberately preserves that same hash — the new setting
        # takes effect only when some finding text happens to change, or when
        # the 3-day TTL expires (Codex P2, PR #1794).
        content_hash = hashlib.sha256(
            f"zero_drop:{alert_priority(cfg)}\n{content}\n{offender_key}".encode()
        ).hexdigest()
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source=ALERT_SOURCE,
            type=ALERT_TYPE,
            content=content,
            priority=alert_priority(cfg),
            created_at=now_iso,
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
        await _keep_surfacing(
            db,
            source=ALERT_SOURCE,
            created=created,
            content_hash=content_hash,
            content=content,
            priority=alert_priority(cfg),
        )
        await observations.supersede_except_hash(
            db,
            source=ALERT_SOURCE,
            type=ALERT_TYPE,
            keep_content_hash=content_hash,
            resolved_at=now_iso,
            resolution_notes="superseded by a new zero-drop board state",
        )
    except Exception:
        logger.warning("zero_drop alert write failed", exc_info=True)
        return "alert_failed"
    return "created" if created else "unchanged"


async def _maintain_blind_alert(
    db,
    *,
    degraded: dict,
    frozen: list[str],
    db_path: Path | str | None = None,
    lock_evidence: dict | None = None,
    degraded_since: dict | None = None,
) -> str:
    """Announce a BLIND detector — separately from what it found.

    This is the failure the rest of the design guards against arriving through
    the other door. A dead detector is caught by the heartbeat. A LIVE detector
    with a permanently failing leg is not: it keeps pulsing, keeps writing a
    run record, and keeps the board exactly as it was — so an expired ``gh``
    token freezes the branch classes forever while every health surface reads
    green and the last alert says whatever it said last week. That is the
    stale, confident, wrong zero this subsystem exists to prevent, reached
    without anything ever reporting an error.

    Emitted in ``observe`` mode as well as ``alert``: the mode lever governs
    egress about FINDINGS, and a broken instrument is not a finding. Hashed on
    the set of blind legs, so recovery resolves it and a change of legs
    supersedes rather than dedupes.
    """
    import hashlib

    from genesis.db.crud import observations

    now_iso = _now()
    if not degraded:

        async def _resolve():
            await observations.resolve_by_source_and_type(
                db,
                source=BLIND_SOURCE,
                type=ALERT_TYPE,
                resolved_at=now_iso,
                resolution_notes="all zero-drop legs are reading again",
            )

        # NOT the class reconcile's failure: these are single-statement writes,
        # which DO wait out busy_timeout, so a lock lost here means a writer
        # held the slot past it (9 measured `alert_failed` runs; in 6 the
        # heartbeat also lost the lock seconds later). The retry is for that,
        # and a give-up records who held it — on this path the holder is the
        # whole answer. A non-lock failure is reported exactly as before.
        try:
            _r, n, ms, lock_exc = await _retry_on_lock(db, _resolve, label="blind-alert resolve")
        except Exception:
            logger.warning("zero_drop blind-alert resolve failed", exc_info=True)
            return "resolve_failed"
        if lock_exc is not None:
            await _record_lock_giveup(
                db_path,
                label="blind-alert resolve",
                exc=lock_exc,
                attempts=n,
                elapsed_ms=ms,
                sink=lock_evidence,
            )
            return "resolve_failed"
        return "resolved"

    legs = ",".join(sorted(degraded))
    # The cause text embeds WORKTREE PATHS (a failed status call names the path
    # it failed on), which this process did not author — the same untrusted
    # content the findings alert neutralises. Sanitising one renderer and not
    # its sibling is how that class survives: the findings alert got this
    # treatment and this one, written in the same change, did not. 400 is the
    # diagnostic budget, not the 160-char identity budget — a cause blob is
    # worth more room.
    causes = _bounded(_neutralise(json.dumps(degraded, default=str)), 400)
    # DERIVED from the frozen set the caller already computed, never asserted
    # alongside it. The old text said the affected classes were FROZEN in every
    # case, which is false for PARTIAL degradation: one unreadable worktree
    # holds that identity and reconciles the other 164, so the board DID move
    # and the alert said it could not have (Codex P2, PR #1794). A checkable
    # runtime claim that contradicts the code is worse than a vaguer one — it
    # tells an operator not to trust a board that is in fact current.
    if frozen:
        effect = (
            f"Classes FROZEN: {','.join(sorted(frozen))} — nothing new is detected there "
            f"and nothing already found is resolved, so those counts are not a "
            f"measurement until this clears."
        )
    else:
        effect = (
            "No class was frozen: the affected items are HELD individually and every "
            "other item reconciled normally, so the counts are current but incomplete."
        )
    # How long each leg has been blind (#4017): a chronic leg and a one-off
    # read identically in a bare key set, and an alarm that is always on is
    # noise. Derived integers only (see `_persistence_text`); the content hash
    # below quantises digits, so the ticking age rewrites this row in place
    # rather than minting a new one per sweep.
    persistence = _bounded(_neutralise(_persistence_text(degraded, degraded_since)), 200)
    content = (
        f"The zero-drop detector is BLIND on: {legs}. {effect} {persistence}Cause: {causes}"
    )
    # Hash the RENDERED content, plus the UNBOUNDED causes. The hash covered
    # only the degradation KEYS while the text carried the CAUSES, so a leg that
    # stayed broken for a NEW reason deduped against the standing alert and the
    # obsolete cause persisted until the 3-day TTL happened to re-mint it
    # (Codex P2, PR #1794). Hashing the text closes that by construction —
    # there is nothing left to keep in sync — and the full causes are folded in
    # because the rendered ones are bounded at 400 chars, so a change confined
    # to the truncated tail must still supersede. This is the shape the sibling
    # findings alert already used, one function away.
    #
    # DIGITS ARE QUANTISED FOR THE IDENTITY ONLY, and the rendered text keeps
    # the real numbers. Hashing them raw traded a stale alert for an alert
    # storm: the worktree cause reads "N of M worktrees unreadable" where M is
    # the REGISTERED WORKTREE COUNT — a property of the repository, not of the
    # fault, and one that moves constantly here (MEASURED 161 -> 165 inside a
    # single session, plus a daily reap). One permanently unreadable worktree
    # would therefore mint a fresh high-priority row every sweep for a fault
    # that had not changed, which forfeits the dedup this hash exists to
    # provide. What it costs: a fault whose SCALE changes but whose words do
    # not (1 unreadable -> 47) no longer supersedes. The open row's text is
    # rewritten in place on that sweep instead (`_keep_surfacing`), so it shows
    # the current numbers while keeping its row and its report history; the
    # live counts are also in the run record, re-rendered by `zero_drop_status`.
    # In the morning report's Standing Items such a rewrite still reads
    # [unchanged]: change is judged by row identity, not digits, the same
    # trade this hash makes.
    _identity = re.sub(
        r"\d+",
        "#",
        f"{content}\n{json.dumps(degraded, default=str, sort_keys=True)}",
    )
    content_hash = hashlib.sha256(f"zero_drop_blind:{_identity}".encode()).hexdigest()
    # The row an EARLIER attempt created, if any. Each step below commits on
    # its own, so a lock lost after the create leaves the row in place; the
    # retry's create then dedups to None, and without this it would report
    # "unchanged" and skip the surfacing carry-over the new row still needs
    # (carry_surfacing is idempotent, so running it again is safe).
    first_created: dict[str, str | None] = {"id": None}

    async def _write():
        created = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source=BLIND_SOURCE,
            type=ALERT_TYPE,
            content=content,
            priority="high",
            created_at=now_iso,
            content_hash=content_hash,
            skip_if_duplicate=True,
        )
        first_created["id"] = first_created["id"] or created
        await _keep_surfacing(
            db,
            source=BLIND_SOURCE,
            created=first_created["id"],
            content_hash=content_hash,
            content=content,
            priority="high",
        )
        await observations.supersede_except_hash(
            db,
            source=BLIND_SOURCE,
            type=ALERT_TYPE,
            keep_content_hash=content_hash,
            resolved_at=now_iso,
            resolution_notes="superseded by a new zero-drop blindness state",
        )

    try:
        _r, n, ms, lock_exc = await _retry_on_lock(db, _write, label="blind-alert write")
    except Exception:
        logger.warning("zero_drop blind-alert write failed", exc_info=True)
        return "alert_failed"
    if lock_exc is not None:
        await _record_lock_giveup(
            db_path,
            label="blind-alert write",
            exc=lock_exc,
            attempts=n,
            elapsed_ms=ms,
            sink=lock_evidence,
        )
        return "alert_failed"
    return "created" if first_created["id"] else "unchanged"


async def run_zero_drop_worker(
    *,
    trigger: str = "manual",
    force: bool = False,
    db_path: Path | str | None = None,
    repo_path: str | None = None,
) -> dict:
    """One detector sweep. Returns the outcome dict, never raises."""
    try:
        return await _run(
            trigger=trigger,
            force=force,
            db_path=db_path or genesis_db_path(),
            repo_path=repo_path or str(repo_root()),
        )
    except Exception as exc:  # noqa: BLE001 — detached: report, never raise
        return {"status": "failed", "detail": f"{type(exc).__name__}: {exc}"}


async def _run(*, trigger: str, force: bool, db_path: Path | str, repo_path: str) -> dict:
    # The env variable suppresses the SESSION-BOUNDARY spawn only, which is
    # what it is for: "don't sweep from this session". It deliberately does NOT
    # stop the daily hygiene run, and that scoping is a fix, not an oversight.
    #
    # Honouring it on every trigger looked stricter and was worse. The variable
    # is per-process, so `_subsystem_enabled` in the health manifest — running
    # in the server, which cannot read another process's environment — goes on
    # reporting the detector enabled while its pulse has stopped, and the
    # overdue alarm fires forever. That is precisely the permanent false alarm
    # that branch of `_subsystem_enabled` exists to prevent, bought by using
    # the documented kill switch in the documented way.
    #
    # Real disablement is the CONFIG (`enabled: false` / `mode: off`), checked
    # immediately below: it is durable, cross-process readable, and it is what
    # the health manifest already consults, so disabling the detector there
    # silences the pulse and the alarm together.
    if trigger == "session_start" and os.environ.get("GENESIS_ZERO_DROP_DISABLED") == "1":
        return {"status": "skipped_disabled"}
    mode = effective_mode()
    if mode == "off":
        return {"status": "skipped_off"}

    root = _zero_drop_root()
    root.mkdir(parents=True, exist_ok=True)
    lock_fh = (root / LOCK_FILENAME).open("w")
    try:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {"status": "lock_busy"}
        try:
            return await _run_locked(
                trigger=trigger,
                force=force,
                db_path=db_path,
                repo_path=repo_path,
                mode=mode,
            )
        except Exception as exc:  # noqa: BLE001 — re-raised; the caller reports
            # A FAILED sweep must still replace the run record, or a record
            # that CAUSES the failure survives it. `_run_locked` writes the
            # record at exactly one place, its last statement, so before this
            # every raise left the previous record untouched — and when the
            # cause was IN that record (a naive `computed_at`), each sweep read
            # it, died at the same line and wrote nothing, forever. Catching
            # the one known crash is not enough on its own: what makes the
            # failure PERMANENT is the record outliving the run, and only
            # replacing it closes that for causes nobody has thought of yet.
            #
            # Written under the SAME flock as the sweep, deliberately. The
            # obvious home is `run_zero_drop_worker`'s handler, but the lock is
            # released before the exception reaches it, so a concurrent sweep's
            # good record could be clobbered by this failure record.
            _write_failure_record(trigger=trigger, mode=mode, exc=exc)
            raise
    finally:
        lock_fh.close()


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
        now_iso = datetime.now(UTC).isoformat()
        failure_degraded = {"sweep_failed": f"{type(exc).__name__}: {exc}"[:300]}
        # Carry the probe cursors and the persistence clock across the failure
        # record. Replacing the record is what clears a wedge, but it must not
        # also reset where the capped probe loops stopped or how long a leg
        # has been degraded: both are facts about the PREVIOUS runs, not about
        # this failed one, and losing them re-starves the probe tail and
        # restarts every chronic leg's clock at every crash.
        prior = read_last_run()
        cursors = prior.get("probe_cursors")
        # The failure clock is computed over THIS record's degraded set, then
        # every prior leg's clock is preserved unchanged underneath it
        # (``_preserved_degraded_since``): computing over ``sweep_failed``
        # alone would drop each prior leg, and the next measured sweep would
        # report a still-broken leg as newly degraded with run count 1 even
        # though no healthy measurement intervened. ``degraded`` itself stays
        # ``sweep_failed``-only — nothing was measured this run, so no leg is
        # re-asserted degraded; the preserved clocks bridge over this failed
        # record in ``_compute_degraded_since`` and clear only when a leg is
        # actually measured healthy.
        degraded_since = {
            **_preserved_degraded_since(prior),
            **_compute_degraded_since(prior, failure_degraded, now_iso),
        }
        record = {
            "version": 1,
            "computed_at": now_iso,
            "trigger": trigger,
            "mode": mode,
            "status": "failed",
            "degraded": failure_degraded,
            "degraded_since": degraded_since,
            "probe_cursors": dict(cursors) if isinstance(cursors, dict) else {},
            "ancestry_proofs": _prior_ancestry_proofs(prior),
            # Carried with the proofs it describes, so negatives the prior
            # record proved complete stay trusted across the failure.
            "ancestry_proofs_shallow": _ancestry_proofs_shallow(prior),
            "coverage": f"FROZEN: {','.join(ALL_CLASSES)}",
            "frozen_classes": list(ALL_CLASSES),
            "notes": ["record replaced by a FAILED sweep — nothing was measured"],
        }
        _atomic_write_json(last_run_path(), record)
    except Exception:
        logger.warning("zero_drop could not record its own failure", exc_info=True)


async def _run_locked(
    *, trigger: str, force: bool, db_path: Path | str, repo_path: str, mode: str
) -> dict:
    cfg = load_config()
    prior = read_last_run()
    # A FAILED prior debounces on a SHORT floor rather than the full interval.
    #
    # Two mistakes are available here and the first draft made the second. A
    # failure must not buy a full hour of silence — that would turn the record
    # that fixes a wedge into a slower wedge. But exempting it ENTIRELY is worse
    # than the behaviour it replaced: before the failure record existed a crash
    # wrote nothing, so the previous (usually `ok`) record still debounced and a
    # crash loop was capped at one sweep per interval. Removing the debounce
    # removed that cap, and the raise that is caught nowhere — `get_raw_db` on a
    # corrupt or unreadable database — happens AFTER both expensive legs have
    # run. A persistent DB fault would therefore replay the whole sweep on every
    # session boundary: MEASURED at ~14-20s including a live `ls-remote` and a
    # ~1700-PR `gh` listing, where it used to replay hourly.
    #
    # So the floor is derived from that cost rather than picked: at 5 minutes a
    # persistently failing detector spends under 7% of wall-clock sweeping,
    # while a transient fault still recovers in minutes instead of an hour.
    debounce_minutes = (
        FAILED_RETRY_FLOOR_MINUTES
        if prior.get("status") == "failed"
        else knob_int(cfg, "min_interval_minutes")
    )
    if not force and _within_minutes(prior.get("computed_at"), debounce_minutes):
        return {"status": "debounced"}

    run_id = uuid.uuid4().hex
    started = time.monotonic()
    now_dt = datetime.now(UTC)
    now_iso = now_dt.isoformat()
    degraded: dict[str, str] = {}
    # Stage counts are NAMESPACED PER LEG, never merged into one flat dict.
    # The two legs share key names (both have a `too_young`), so a flat merge
    # silently overwrote the branch count with the worktree one and the
    # accounting stopped summing to its denominator — MEASURED on the live
    # acceptance replay 2026-09-05: 202 counted against 209 refs, seven
    # branches suppressed with no stage to account for them. A suppression
    # audit that does not add up is the failure this whole record exists to
    # make impossible.
    stages: dict[str, dict[str, int]] = {}
    notes: list[str] = []
    # Where the capped probe loops stopped LAST run (#4017). Seeded from the
    # prior record and carried forward unchanged on any run that never reaches
    # the probes (a degraded branch leg), so a freeze cannot reset the resume
    # point and re-starve the same tail.
    probe_cursors: dict[str, str | None] = {
        "push": _prior_cursor(prior, "push"),
        "ancestry": _prior_cursor(prior, "ancestry"),
    }
    # Ancestry verdicts established by earlier sweeps, reused (and pruned to
    # this sweep's pairs) in `_resolve_merge_ancestry`. Seeded from the prior
    # record and carried forward unchanged on any run that never reaches the
    # branch leg, for the same reason the cursors are: a freeze must not
    # discard proofs already established.
    ancestry_proofs: dict[str, bool] = _prior_ancestry_proofs(prior)
    # Provenance for those proofs, carried unchanged until the branch leg
    # re-measures it this sweep (see `_prior_ancestry_proofs`).
    ancestry_proofs_shallow = _ancestry_proofs_shallow(prior)

    # ── Branch legs: for-each-ref + ls-remote + full PR history ──────────────
    resolved_base = await _resolve_base_ref(repo_path)
    if resolved_base is None:
        base_ref = DEFAULT_BASE_REF
        notes.append(f"base_ref_unresolved_using={DEFAULT_BASE_REF}")
    elif not is_safe_base_ref(resolved_base):
        # `%`, `(` and `)` are LEGAL in a git ref name (MEASURED against
        # `git check-ref-format --branch`), and `base` is spliced into a git
        # FORMAT string where `%(...)` is a directive. `list_local_branches`
        # already refuses such a base — so passing it through meant the branch
        # detector failed on EVERY sweep, permanently, on a default branch
        # nobody was going to rename back (Codex P2, PR #1794). Falling back is
        # what the formatter's own contract says the caller should do.
        #
        # A DISTINCT note, not the one above: "could not resolve a base" and
        # "resolved one we cannot safely format" send a reader to different
        # places, and today the second produced no note at all — the run looked
        # clean while the branch classes were frozen.
        base_ref = DEFAULT_BASE_REF
        notes.append(f"base_ref_unsafe_using={DEFAULT_BASE_REF}")
    else:
        base_ref = resolved_base
    branch_findings: dict[str, list[dict]] | None = None
    branch_held: set[str] = set()
    local = await list_local_branches(repo_path, base=base_ref)
    remote = await list_remote_heads(repo_path)
    # The PR listing MUST resolve its slug from the same repository the branches
    # came from. gh's default runner pins cwd to genesis.env.repo_root(), so a
    # --repo-path pointing anywhere else would join this repo's branches against
    # a DIFFERENT repo's PR history — every branch reads "no PR" and the entire
    # board becomes false positives, silently and plausibly.
    prs = await list_all_prs(limit=knob_int(cfg, "max_prs"), runner=_gh_runner(repo_path))
    if "error" in local:
        degraded["branches"] = f"for-each-ref: {local['error']}"
    elif "error" in remote:
        degraded["branches"] = f"ls-remote: {remote['error']}"
    elif "error" in prs:
        degraded["branches"] = f"pr history: {prs['error']}"
    elif prs.get("limit_hit"):
        # A capped history turns a merged branch into a false "stranded"
        # finding, so the classes FREEZE rather than run on a partial join.
        degraded["branches"] = f"pr history capped at {knob_int(cfg, 'max_prs')} (limit_hit)"
    else:
        # SHA evidence, gathered before classification because the classifier
        # is pure. `repo` is the LIVE-resolved slug the PR listing actually
        # queried, so the fork filter and the PR history can never disagree
        # about which repository is "ours".
        owner = (prs.get("repo") or "").split("/")[0] or None
        # ONE wall clock shared by both probe loops, derived the same way the
        # worktree leg's is. The branch legs previously had only a probe COUNT
        # cap, which bounds calls and not time.
        branch_deadline = time.monotonic() + _worktree_budget_s(cfg)
        pushed = await _resolve_push_states(
            repo_path,
            local["branches"],
            remote["heads"],
            knob_int(cfg, "max_ancestry_probes"),
            deadline=branch_deadline,
            resume_from=probe_cursors["push"],
        )
        probe_cursors["push"] = pushed.get("next_probe_cursor")
        for row in local["branches"]:
            count = pushed["local_only"].get(row["branch"])
            if count:
                row["local_only"] = count
        index, _ = index_prs_by_head(prs["prs"], owner=owner)
        ancestry_cursor: dict = {}
        ancestry = await _resolve_merge_ancestry(
            repo_path,
            local["branches"],
            index,
            knob_int(cfg, "max_ancestry_probes"),
            deadline=branch_deadline,
            resume_from=probe_cursors["ancestry"],
            cursor_out=ancestry_cursor,
            prior_proofs=ancestry_proofs,
        )
        probe_cursors["ancestry"] = ancestry_cursor.get("next_cursor")
        # Only definitive verdicts persist (``None`` may become answerable
        # after a fetch), and only for pairs probed or seeded THIS sweep —
        # which is exactly the returned map, so proofs for vanished pairs
        # prune themselves instead of accumulating in the record forever.
        #
        # A NEGATIVE verdict additionally persists only when this history is
        # proven complete right now (Codex P2, PR #5625): in a shallow clone
        # `False` can mean "the connecting path is past the cut", and caching
        # it would skip every later probe of a pair that `--unshallow` may
        # already have made reachable. Positives always persist — reachability
        # found in the history on hand is reachability. An unanswerable
        # shallow probe (`None`) is treated as shallow here, the safe side:
        # the negative is re-probed next sweep instead of trusted.
        shallow = await is_shallow_repository(repo_path)
        ancestry_proofs_shallow = (
            "true" if shallow is True else "false" if shallow is False else "unknown"
        )
        ancestry_proofs = {
            k: v
            for k, v in ancestry.items()
            if isinstance(v, bool) and (v or shallow is False)
        }
        classified = classify_branches(
            local["branches"],
            push_states=pushed["push_states"],
            prs=prs["prs"],
            now=now_dt,
            min_age_hours=knob_int(cfg, "branch_min_age_hours"),
            repo_owner=owner,
            ancestry=ancestry,
        )
        branch_findings = classified["findings"]
        branch_held = classified["held"]
        if owner is None:
            notes.append("repo_owner_unresolved_fork_prs_not_excluded")
        # TERMINAL and META are separate keys, not one flat dict with a comment
        # telling readers which is which. Flattened, the sum-to-refs_total
        # invariant — the thing that makes suppression auditable — is broken on
        # the record actually PUBLISHED while still holding on the intermediate
        # value the tests check, so the guarantee reads as kept and is not.
        # A structural boundary cannot be misread by a consumer.
        stages["branches"] = {
            "terminal": classified["stages"],
            "meta": {
                "prs_scanned": len(prs["prs"]),
                "fork_prs_ignored": classified["ignored_forks"],
                # Probes PERFORMED this sweep, not proofs in the map: a
                # reused prior proof is in `ancestry` without a probe, and
                # counting it would overstate this sweep's cost.
                "ancestry_probes": ancestry_cursor.get("probes_used", len(ancestry)),
                "held_total": len(branch_held),
                # The push-probe cost and stopping point, published so the next
                # budget question is answerable from the record (#4017) instead
                # of re-measured by parsing 191 summaries by hand.
                "push_probes": pushed.get("probes_used", 0),
                "push_probe_elapsed_s": pushed.get("probe_elapsed_s", 0.0),
                "push_probe_cursor": pushed.get("next_probe_cursor"),
                "ancestry_probe_cursor": probe_cursors["ancestry"],
            },
        }
        _assert_sums(stages["branches"], "refs_total", degraded, "branches")

        # A branch this run could not MEASURE is the detector being partially
        # blind, and blindness has exactly one channel: `degraded`. Without
        # this, a sweep whose ancestry probes all hit the budget or the
        # wall-clock deadline held every affected branch and still published
        # `status: ok` / `coverage: all classes swept` / `blind: false`,
        # because `frozen` is derived from which CLASSES applied and both of
        # these did. The worktree leg has always announced its own budget
        # overrun (`worktrees_budget` below); this is the branch half of that
        # same statement, which was missing.
        if unmeasured := classified.get("unmeasured"):
            detail = ", ".join(f"{k}={v}" for k, v in sorted(unmeasured.items()))
            degraded["branches_unmeasured"] = (
                f"{sum(unmeasured.values())} of {classified['stages']['refs_total']} "
                f"ref(s) could not be measured ({detail}); those are held, the "
                f"rest reconciled"
            )

    # ── Worktree leg: independent of the branch legs ─────────────────────────
    dirty_findings: list[dict] | None = None
    dirty_held: set[str] = set()
    observed = await _observe_worktrees(repo_path, budget_s=_worktree_budget_s(cfg))
    if observed["held"] is None:
        # The enumeration itself failed — no per-item granularity to fall back
        # on, so the whole class freezes.
        degraded["worktrees"] = "; ".join(observed["errors"])[:300]
    else:
        classified_wt = classify_worktrees(
            observed["observations"],
            now=now_dt,
            min_age_hours=knob_int(cfg, "worktree_min_age_hours"),
        )
        dirty_findings = classified_wt["findings"]
        # Age-gated AND unreadable worktrees are both held: the class still
        # reconciles what it read, and neither kind can resolve a finding.
        dirty_held = classified_wt["held"] | observed["held"]
        stages["worktrees"] = {
            "terminal": classified_wt["stages"],
            "meta": {
                "prunable_skipped": observed["prunable"],
                "archived_skipped": observed.get("archived", 0),
                "unreadable": len(observed["errors"]),
                "unvisited_over_budget": observed["unvisited"],
                "slowest_status_s": observed.get("slowest_status_s", 0.0),
                "untracked_unchecked": observed.get("untracked_unchecked", 0),
                "held_total": len(dirty_held),
                # `worktrees_total` in `terminal` counts what was OBSERVED; this
                # counts what was REGISTERED. They differ by exactly the four
                # skip cases, and publishing both lets a reader SEE the gap
                # instead of inferring it.
                "worktrees_registered": observed["total"],
            },
        }
        _assert_sums(stages["worktrees"], "worktrees_total", degraded, "worktrees")
        if observed["unvisited"]:
            degraded["worktrees_budget"] = (
                f"{observed['unvisited']} worktree(s) never visited — the leg ran out of "
                f"its wall-clock budget; their findings are held"
            )
        if observed["errors"]:
            degraded["worktrees"] = (
                f"{len(observed['errors'])} of {observed['total']} "
                f"worktrees unreadable (their findings are held, the rest reconciled): "
                + "; ".join(observed["errors"])[:200]
            )

    # ── Reconcile only the classes whose sweep COMPLETED ─────────────────────
    escalation_k = knob_int(cfg, "escalation_k")
    applied: dict[str, dict] = {}
    # {unit: {error, attempts, elapsed_ms, snapshot, writer_pids}} for every
    # write unit that gave up on the DB lock this run.
    lock_evidence: dict[str, dict] = {}
    counts: dict[str, int] = {}
    alert_state = "skipped"
    blind_state = "skipped"
    from genesis.db.connection import get_raw_db

    async def _apply(db, cls: str, present: list[dict], held: set[str]) -> None:
        """Reconcile ONE class, isolated. A class that raises degrades ITSELF.

        Without this isolation a single failure — an unexpected DB error, a
        constraint nobody anticipated — propagated out of the sweep and took
        the other two classes, the heartbeat and the run record with it, and
        the only symptom was an overdue pulse two days later.
        """
        try:
            result, attempts, elapsed_ms, lock_exc = await _retry_on_lock(
                db,
                lambda: zd_crud.apply_sweep(
                    db,
                    class_=cls,
                    present=present,
                    run_id=run_id,
                    now=now_iso,
                    escalation_k=escalation_k,
                    held=held,
                ),
                label=f"reconcile of {cls}",
            )
            if lock_exc is not None:
                await _record_lock_giveup(
                    db_path,
                    label=f"reconcile of {cls}",
                    exc=lock_exc,
                    attempts=attempts,
                    elapsed_ms=elapsed_ms,
                    sink=lock_evidence,
                )
                # No SQLite error name here: this text is the blindness alert's
                # identity, and the name can flip between BUSY and BUSY_SNAPSHOT
                # for one unchanged fault (digits are quantised out of the hash,
                # words are not). The name lives in `lock_evidence` and the log;
                # the elapsed time is what tells an instant loss from a long
                # holder anyway.
                degraded[cls] = (
                    f"reconcile failed after {attempts} attempts, {elapsed_ms} ms: "
                    f"{type(lock_exc).__name__}: {lock_exc}"
                )[:200]
                return
            applied[cls] = result
            if attempts > 1:
                applied[cls]["lock_retries"] = attempts - 1
            if applied[cls].get("duplicate_identities"):
                # Two entries for one identity in a single sweep is bug-shaped,
                # not routine — the store survives it, but a count that lands
                # only in last_run.json is a count nobody reads. Degraded, so it
                # reaches the blindness alarm like any other leg fault.
                degraded[f"{cls}_duplicates"] = (
                    f"{applied[cls]['duplicate_identities']} duplicate identity/identities "
                    f"in one sweep — first sighting kept"
                )
        except Exception as exc:  # noqa: BLE001 — one class, not the sweep
            logger.warning("zero_drop reconcile failed for class %s", cls, exc_info=True)
            degraded[cls] = f"reconcile failed: {type(exc).__name__}: {exc}"[:200]

    async with contextlib.AsyncExitStack() as stack:
        db = await stack.enter_async_context(get_raw_db(str(db_path)))
        units: list[tuple[str, list[dict], set[str]]] = []
        if branch_findings is not None:
            units += [(cls, branch_findings[cls], branch_held) for cls in BRANCH_CLASSES]
        if dirty_findings is not None:
            units.append((CLASS_DIRTY, dirty_findings, dirty_held))
        for i, (cls, present, held) in enumerate(units):
            await _apply(db, cls, present, held)
            if db.in_transaction:
                # A class failed AND could not roll itself back, so this
                # connection still carries its half-finished rows. Every later
                # write here — the next class, the alerts, the heartbeat —
                # would commit them while the run record reports the class as
                # not applied. Closing discards them; the tail of the run gets
                # a fresh connection, and the classes not yet reconciled are
                # skipped rather than run on it, so the failure stays one
                # run's worth of FROZEN classes, reported as such.
                logger.error(
                    "zero_drop: the connection is unusable after class %s; "
                    "discarding it and skipping the remaining classes",
                    cls,
                )
                for later, _present, _held in units[i + 1 :]:
                    degraded[later] = "skipped: the connection was unusable after a failed rollback"
                await db.close()
                db = await stack.enter_async_context(get_raw_db(str(db_path)))
                break

        # These are REPORTING reads, and they run after the sweep has already
        # committed. Letting one raise would throw away the run record, the
        # heartbeat and the blindness alarm for a failure that changed nothing
        # in the store — losing the report of a sweep that actually happened,
        # and losing it hardest in the degraded case where the report matters
        # most. Degrade the numbers instead, and say the numbers are missing.
        counts: dict[str, int] = {}
        open_rows: list[dict] = []
        try:
            counts = await zd_crud.counts_by_status(db)
            open_rows = await zd_crud.list_findings(db, statuses=("open",))
        except Exception as exc:  # noqa: BLE001 — the sweep already landed
            logger.warning("zero_drop store read failed after the sweep", exc_info=True)
            degraded["store_read"] = f"{type(exc).__name__}: {exc}"[:200]

        # The counts come from the WHOLE store, so a run that froze a class is
        # reporting rows it did not measure this time. Every surface that shows
        # the number shows what the number covers.
        frozen = [c for c in ALL_CLASSES if c not in applied]
        coverage = "all classes swept" if not frozen else f"FROZEN: {','.join(frozen)}"
        if mode == "alert" and "store_read" not in degraded:
            alert_state = await _maintain_alert(
                db,
                cfg=cfg,
                findings=[
                    {
                        "class": r["class"],
                        "branch": r["branch"],
                        "ahead_count": r["ahead_count"],
                        "escalated": bool(r["escalated_at"]),
                    }
                    for r in open_rows
                ],
                total=len(open_rows),
                coverage=coverage,
            )
            if alert_state in ("alert_failed", "resolve_failed"):
                degraded["alert"] = alert_state
        # Blindness is reported in EVERY running mode: the lever governs egress
        # about findings, and a broken instrument is not a finding. The
        # persistence clock is computed against the degraded set as it stands
        # NOW and passed in, so the alert can say how long each leg has been
        # blind; it is recomputed below once late keys (a failed blind-alert
        # write) have joined `degraded`, from the same prior record, so the
        # two computations agree on every key they share.
        degraded_since = _compute_degraded_since(prior, degraded, now_iso)
        blind_state = await _maintain_blind_alert(
            db,
            degraded=degraded,
            frozen=frozen,
            db_path=db_path,
            lock_evidence=lock_evidence,
            degraded_since=degraded_since,
        )
        if blind_state in ("alert_failed", "resolve_failed"):
            # The other half of the pair above, and it was missing. A failed
            # RESOLVE is the worse direction: the detector has recovered, the
            # run would publish `ok` with `degraded=none` on the heartbeat, and
            # a stale high-priority blindness alert stays open saying the board
            # cannot be trusted. Reported here, the run reads `degraded` and the
            # contradiction is visible instead of being split across two
            # surfaces that disagree (Codex P2, PR #1794).
            degraded["blind_alert"] = blind_state
        if db.in_transaction:
            # An alert write lost the lock and its rollback failed too. Every
            # alert step commits on its own, so what is pending is that failed
            # write; the heartbeat's commit below must not flush it.
            logger.error("zero_drop: connection unusable after the alerts; reopening")
            await db.close()
            db = await stack.enter_async_context(get_raw_db(str(db_path)))
        await _emit_heartbeat(
            db,
            detail=(
                f"trigger={trigger} open={len(open_rows)} coverage={coverage} "
                f"degraded={','.join(sorted(degraded)) or 'none'}"
            ),
        )

    duration_s = round(time.monotonic() - started, 2)
    status = "degraded" if degraded else "ok"
    # Final persistence clock, over the FINAL degraded set (a failed alert
    # write may have joined it after the blind alert was maintained).
    degraded_since = _compute_degraded_since(prior, degraded, now_iso)
    record = {
        "version": 1,
        "run_id": run_id,
        "computed_at": now_iso,
        "trigger": trigger,
        "mode": mode,
        "status": status,
        "duration_s": duration_s,
        "base_ref": base_ref,
        "repo_path": repo_path,
        # Stage counts are the SUPPRESSION AUDIT: every ref is counted in
        # exactly one terminal stage, so what the run hid can be added up.
        "stages": stages,
        "degraded": degraded,
        # #4017: since when, and for how many consecutive sweeps, each degraded
        # key has persisted — the difference between a chronic leg and noise.
        "degraded_since": degraded_since,
        # Resume points for the capped probe loops, carried into the next run.
        "probe_cursors": probe_cursors,
        # Definitive ancestry verdicts for this sweep's pairs, reused next
        # sweep so rotating the probe budget cannot un-prove coverage.
        "ancestry_proofs": ancestry_proofs,
        # Whether the history those verdicts were gathered from was shallow,
        # so a negative verdict is only trusted next sweep when it was
        # proven complete (see `_prior_ancestry_proofs`).
        "ancestry_proofs_shallow": ancestry_proofs_shallow,
        "notes": notes,
        "applied": applied,
        "counts_by_status": counts,
        "open_findings": len(open_rows),
        # Which classes this run actually swept. `open_findings` counts the
        # whole store, so without this a reader cannot tell a measurement from
        # a leftover.
        "coverage": coverage,
        "frozen_classes": frozen,
        "alert": alert_state,
        "blind_alert": blind_state,
        # Who held the DB writer slot when a unit gave up on it. Kept OUT of
        # `degraded`, whose text feeds the blindness alert's dedup hash.
        "lock_evidence": lock_evidence,
    }
    _atomic_write_json(last_run_path(), record)
    return {
        "status": status,
        **{
            k: record[k]
            for k in (
                "open_findings",
                "coverage",
                "degraded",
                "degraded_since",
                "probe_cursors",
                "applied",
            )
        },
    }
