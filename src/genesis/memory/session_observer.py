"""Session observer — async processor for PostToolUse hook observations.

Reads per-session JSONL files written by the PostToolUse hook, batches
them into LLM calls for structured extraction, and stores the results
as memories via MemoryStore.  Called from the awareness loop tick.

The hook writes raw tool observations to:
    ~/.genesis/sessions/{session_id}/tool_observations.jsonl

This processor:
1. Scans for unprocessed JSONL files
2. Batches observations (up to MAX_OBS_PER_LLM_CALL per LLM request)
3. Extracts structured notes via router (call site 21_session_observer)
4. Stores results in memory with source_pipeline="session_observer", the
   session id and self_inference provenance
5. Keeps every line not yet sent in the session's file for a later run
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from genesis.memory import session_observer_config

if TYPE_CHECKING:
    from genesis.memory.store import MemoryStore
    from genesis.routing.router import Router

logger = logging.getLogger(__name__)

# Processing limits
# Sized to keep up with arrivals (~2,780 observable/day measured 2026-12-09; 50 per
# 5-minute run is ~14,400/day): the run is out-of-band and single-flight (awareness loop), so a
# long run makes the next 5-minute tick skip rather than overlap.
MAX_OBS_PER_TICK = 50  # Observations sent per run (owner, 2026-12-09)
MAX_OBS_PER_LLM_CALL = 15  # Observations to batch per LLM call
MAX_PROCESSING_TIME_S = 240.0  # Budget per run (under the 5-minute tick)
# The per-attempt timeout for one provider try of an observer call is the
# setting `session_observer.attempt_timeout_s` (session_observer_config.py:
# default 60 s, 10 to 70). It is passed to route_call, where the delegate
# applies it as its hard timeout (the desk lane passes one the same way), so a
# cut-off provider returns as a timeout failure — the router records its
# breaker failure and advances to the next provider — instead of the run
# budget's outer timeout cancelling route_call from outside, which records
# nothing and restarts at the same provider on the next run. It is sized with
# the `session_observer` retry profile in model_routing.yaml (max_retries: 0,
# max_total_s: 170): a provider admitted just inside that gate, and let through
# at once by its rate gate, still finishes the longest allowed attempt within
# the 240 s run budget (170 + 70, less the run's time before the call, well under
# a second). A rate-gate wait after admission is not
# covered (#6154).
#
# That sizing only holds at the START of a run, though: a later batch may
# begin with only seconds left, so _attempt_timeout_seconds allocates each
# attempt from what is actually left (see there). The outer timeout in
# _send_batch remains the backstop that keeps the whole call inside the run.


def _load_settings() -> session_observer_config.ObserverSettings:
    """This run's settings, read fresh from the settings domain."""
    return session_observer_config.load()


def _attempt_timeout_seconds(remaining_s: float | None, limit_s: float) -> float:
    """One provider attempt's timeout, allocated from the remaining budget.

    At most ``limit_s`` (the ``attempt_timeout_s`` setting), and at most half
    of what is left of the run: the other half is reserved for the fallback
    attempt (and for the router to record the cut-off provider's breaker
    failure on its way there). A batch starting near the end of the run thus
    gets a shorter attempt that still times out *inside* route_call —
    recorded, chain advanced — instead of being cancelled from outside it,
    which records nothing and retries the same slow provider first next run.
    Unbounded (None) keeps the plain per-attempt limit.
    """
    if remaining_s is None:
        return limit_s
    return max(0.0, min(limit_s, remaining_s / 2))


# Files older than this are cleaned up (stale sessions)
STALE_FILE_AGE_S = 7 * 24 * 3600  # 7 days
BACKLOG_WARN_LINES = 300  # kept lines in one session file worth a warning
# Unsent observations wait here, beside the hook's file: only the observer writes
# it, so the hook's size gate on its own file never counts the backlog.
BACKLOG_NAME = "tool_observations.backlog.jsonl"

# A .processing file older than this cannot belong to a live run (240 s budget,
# single-flight) — it was stranded by a crash/restart mid-tick and no future
# tick would ever scan it. Adopted back at tick start.
STALE_PROCESSING_AGE_S = 3600

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)

OBSERVER_PROMPT = """\
You are analyzing tool activity from a coding session. Extract a concise
session note summarizing what happened.

For each batch of tool uses below, produce a JSON object with:
- "notes": array of structured notes, each with:
  - "title": one-line summary (under 80 chars)
  - "type": one of: decision, bugfix, feature, refactor, discovery, investigation, configuration
  - "outcome": one of: completed, attempted, observed
    - completed: the activity shows the command that did it AND its success output
    - attempted: it was tried and failed, or the result is not shown
    - observed: it was read, reviewed, discussed or planned, not done
  - "claims": one entry per pull request the note says was merged or closed
    (also when worded as landed or shipped):
    {"pr": <number>, "repo": "<owner/name>" or null, "action": "merged" or "closed"};
    repo null means this repository; [] when it says none was. Fixing a merge
    conflict, reviewing or opening a pull request is not such a claim.
  - "narrative": 1-3 sentence description of what happened and why
  - "files": array of file paths involved (deduplicated)
  - "concepts": array of key technical concepts/terms (max 5)

Evidence rule: never write that something was merged, closed, pushed,
deployed, fixed or passed unless the activity shows the command that did it
and its success output. Reading a pull request, its review comments or a
diff is "observed", not "completed"; say what was actually seen.

Focus on SUBSTANCE:
- What files were read/modified and why
- What commands were run and their purpose
- What was discovered or decided
- Skip: routine reads with no follow-up, glob/grep with no actionable result

Consolidate related tool uses into single notes. A Read followed by Edit
on the same file is one note, not two.

Respond with JSON inside triple backticks:

```json
{
  "notes": [
    {
      "title": "Over-fetch 3x when memory_recall filters are active",
      "type": "bugfix",
      "outcome": "completed",
      "claims": [],
      "narrative": "Wing/room post-retrieval filter returned too few results because it filtered after limiting. Edited core.py to over-fetch 3x when filters are active; the test run shown passed.",
      "files": ["src/genesis/mcp/memory/core.py"],
      "concepts": ["memory_recall", "post-retrieval filtering", "wing/room taxonomy"]
    }
  ]
}
```

If the tool activity has no extractable substance (e.g., only glob searches
with no follow-up), return: `{"notes": []}`

Here is the tool activity to analyze:

{observations_text}
"""


# A session whose batch has failed this many runs in a row is stuck: its later
# lines wait behind the same batch and every run costs it a model call. It is
# retried only every STUCK_AFTER_FAILED_RUNS-th run afterwards, and the health
# alerts report it (stuck_sessions) so it is visible outside the server log.
STUCK_AFTER_FAILED_RUNS = 12

# Session directory name -> runs in a row without a successful batch. A
# failed (or, once stuck, deferred) session goes after the others on later
# runs, so two failing sessions cannot take the run's attempts (it stops after
# two failures) every time and starve healthy ones. The streak advances on a
# deferred run too, so it is what makes the every-Nth retry cadence move.
# In-process only; pruned to the sessions still waiting, cleared on success.
_FAILED_RUNS: dict[str, int] = {}


def stuck_sessions() -> dict[str, int]:
    """Sessions whose batch has not succeeded for STUCK_AFTER_FAILED_RUNS runs
    in a row, with the streak length. Read by the health alerts; empty once a
    session makes progress (its streak is cleared) or stops waiting (pruned)."""
    return {
        name: runs for name, runs in _FAILED_RUNS.items()
        if runs >= STUCK_AFTER_FAILED_RUNS
    }


@dataclass
class SessionNote:
    """A single extracted session note."""

    title: str
    note_type: str
    narrative: str
    files: list[str] = field(default_factory=list)
    concepts: list[str] = field(default_factory=list)
    # completed | attempted | observed; anything else is stored as observed.
    outcome: str = "observed"
    # (pr, repo or None, "merged" | "closed") per merge/close the note claims;
    # None when the model's list was malformed.
    claims: list[tuple[int, str | None, str]] | None = field(default_factory=list)


@dataclass
class ProcessingResult:
    """Summary of one processing cycle."""

    files_processed: int = 0
    observations_read: int = 0
    notes_extracted: int = 0
    notes_stored: int = 0
    llm_calls: int = 0
    errors: int = 0
    elapsed_s: float = 0.0
    observations_sent: int = 0  # reached a model call that succeeded
    observations_kept: int = 0  # written back for a later tick
    invalid_lines: int = 0  # unparseable lines, dropped


def _sessions_dir() -> Path:
    return Path(os.path.expanduser("~/.genesis/sessions"))


def _find_observation_files() -> list[Path]:
    """Find all unprocessed tool_observations.jsonl files."""
    sessions_dir = _sessions_dir()
    if not sessions_dir.exists():
        return []
    files = []
    for session_dir in sessions_dir.iterdir():
        if not session_dir.is_dir():
            continue
        obs_file = session_dir / "tool_observations.jsonl"
        backlog = session_dir / BACKLOG_NAME
        if _non_empty(obs_file) or _non_empty(backlog):
            files.append(obs_file)
    return files


def _non_empty(path: Path) -> bool:
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def _format_observations_for_prompt(observations: list[dict]) -> str:
    """Format a batch of observations into readable text for the LLM."""
    lines = []
    for i, obs in enumerate(observations, 1):
        tool = obs.get("tool_name", "?")
        info = obs.get("key_info")
        info = info if isinstance(info, dict) else {}
        output = obs.get("output_summary")
        output = output if isinstance(output, str) else ""

        # Format key info compactly
        info_parts = []
        for k, v in info.items():
            if v:
                info_parts.append(f"{k}={v}")
        info_str = ", ".join(info_parts) if info_parts else "(no input)"

        # Truncate output further for the prompt
        if output and len(output) > 300:
            output = output[:300] + "..."

        lines.append(f"{i}. [{tool}] {info_str}")
        if output:
            lines.append(f"   Output: {output}")
        lines.append("")

    return "\n".join(lines)


def _as_list(value: object) -> list:
    """A note's list field; anything else (null, a bare string) reads as empty."""
    return value if isinstance(value, list) else []


def _parse_notes(response_text: str) -> list[SessionNote]:
    """Parse LLM response into SessionNote objects.

    Raises ValueError for a reply that is not the asked-for JSON (prose, no
    ``notes`` key, a ``notes`` value that is not a list), so the caller keeps
    the batch; ``{"notes": []}`` is a valid empty answer.
    """
    match = _JSON_BLOCK_RE.search(response_text)
    raw = match.group(1).strip() if match else response_text.strip()

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("session observer reply is not JSON") from exc

    if isinstance(data, dict):
        notes_data = data.get("notes")
    elif isinstance(data, list):
        notes_data = data
    else:
        notes_data = None
    if not isinstance(notes_data, list):
        raise ValueError("session observer reply carries no notes list")

    notes = []
    for item in notes_data:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        notes.append(SessionNote(
            title=item.get("title", ""),
            note_type=item.get("type", "discovery"),
            narrative=item.get("narrative", ""),
            files=[str(f) for f in _as_list(item.get("files")) if f],
            concepts=[str(c) for c in _as_list(item.get("concepts")) if c],
            outcome=_outcome(item.get("outcome")),
            claims=_claims(item.get("claims")),
        ))
    if notes_data and not notes:
        # A non-empty notes list with nothing usable in it is not "no notes":
        # settling it as sent would drop the batch behind it, so keep it.
        raise ValueError("session observer reply carried no usable note")
    return notes


def _infer_wing_from_files(files: list[str]) -> str | None:
    """Infer a memory wing from file paths (best effort)."""
    for f in files:
        if "/memory/" in f or "/retrieval" in f:
            return "memory"
        if any(p in f for p in ("/awareness/", "/runtime/", "/guardian/", "/sentinel/",
                                "/hooks/", "/config/", "/.claude/", "/scripts/")):
            return "infrastructure"
        if "/learning/" in f or "/perception/" in f or "/reflection/" in f:
            return "learning"
        if "/routing/" in f or "/providers/" in f:
            return "routing"
        if "/outreach/" in f or "/channels/" in f or "/dashboard" in f:
            return "channels"
        if "/autonomy/" in f or "/tasks/" in f:
            return "autonomy"
    return None


async def process_pending_observations(
    *,
    store: MemoryStore,
    router: Router,
) -> ProcessingResult:
    """Process pending session observations. Called from awareness loop tick.

    Reads JSONL files, batches into LLM calls, stores extracted notes.
    Returns a summary for observability.
    """
    result = ProcessingResult()
    start = time.monotonic()

    # Adopt crash-stranded .processing files before scanning: the finally-
    # restore below only covers files renamed by THIS run, so a mid-tick
    # crash would otherwise strand its renamed files forever.
    # Both are synchronous filesystem walks — keep them off the event loop.
    await asyncio.to_thread(_recover_stale_processing_files)

    obs_files = await asyncio.to_thread(_find_observation_files)
    if not obs_files:
        # No session is waiting any more (e.g. an operator removed the last
        # stuck session's files): prune their streaks now, not only on the
        # path below, or stuck_sessions() reports them indefinitely.
        _FAILED_RUNS.clear()
        return result

    # Settings are read once per run that has work, off the event loop, so a
    # settings_update applies from the next run with no restart. Read here,
    # before anything is renamed: nothing below may await between the renames
    # and the try/finally that settles them. A read that fails must not stop
    # the observer, so the run goes on with the defaults.
    try:
        settings = await asyncio.to_thread(_load_settings)
    except Exception:
        logger.warning(
            "Session observer settings could not be read; using defaults", exc_info=True,
        )
        settings = session_observer_config.ObserverSettings()

    # Atomic rename: move each JSONL to .processing so the hook creates
    # a fresh file for new writes.  This prevents race conditions where
    # the hook appends between our read and truncate.
    processing_files: list[tuple[Path, Path]] = []  # (original, processing)
    age: dict[Path, float] = {}
    backlog_only: list[Path] = []
    # A .processing file beside a live hook file was stranded by a run that
    # died within the stale-file age: fold its lines into the backlog before
    # the rename below would replace it. All folding happens here, before any
    # rename, so a cancel during it leaves nothing renamed; the rename loop
    # below has no await. A session whose fold failed waits for a later run.
    blocked = await asyncio.to_thread(_fold_all_stranded, obs_files)
    for obs_file in obs_files:
        processing_path = obs_file.with_suffix(".jsonl.processing")
        if not obs_file.exists():
            backlog_only.append(obs_file)  # nothing new; its backlog still waits
            continue
        if obs_file in blocked:
            continue
        try:
            mtime = obs_file.stat().st_mtime
        except OSError:
            # File may have been removed or renamed by another process
            continue
        if not _rename_no_replace(obs_file, processing_path):
            continue
        age[processing_path] = mtime
        # rename preserves the source mtime, so an hour-old backlog file
        # would look "stale" to _recover_stale_processing_files the moment
        # it's renamed. Stamp processing start so the guard measures
        # time-since-rename. Best-effort: a missed stamp only matters if
        # the single-flight invariant is ever broken.
        with contextlib.suppress(OSError):
            os.utime(processing_path)
        processing_files.append((obs_file, processing_path))

    if not processing_files and not backlog_only:
        _cleanup_stale_files(obs_files)
        return result

    # Per session, least recently written first: send that session's waiting
    # lines (its backlog, then what the hook wrote since), in the order the hook
    # stamped them, in batches until the run's budget (time, or MAX_OBS_PER_TICK
    # sent) runs out. A batch counts as sent only when its model call succeeded,
    # and progress is recorded batch by batch; every line not sent goes to the
    # session's backlog file for a later run, so nothing read is discarded and a
    # cancel never re-sends a sent batch.
    sessions: list[_Session] = []
    sent_upto: dict[Path, int] = {}
    failed_sessions = 0
    try:
        # A session with only a backlog waits longest: it goes first.
        candidates = [(o.with_suffix(".jsonl.processing"), 0.0) for o in backlog_only]
        candidates += [(proc, age.get(proc, 0.0)) for _orig, proc in processing_files]
        present = {proc.parent.name for proc, _age in candidates}
        for name in [n for n in _FAILED_RUNS if n not in present]:
            del _FAILED_RUNS[name]
        # Advance deferred sessions' streaks for THIS run up front, whether
        # or not the budget-limited loop below ever reaches them: the retry
        # cadence counts runs, not visits. (A session due its retry this
        # run keeps its streak, so a busy run that never reaches it leaves
        # the retry due rather than pushing it a whole cycle out.)
        deferred_this_run = {
            name for name in present
            if (streak := _FAILED_RUNS.get(name, 0)) >= STUCK_AFTER_FAILED_RUNS
            and streak % STUCK_AFTER_FAILED_RUNS
        }
        for name in deferred_this_run:
            _FAILED_RUNS[name] += 1
        ordered = [
            proc for proc, _age in
            sorted(candidates, key=lambda c: (_FAILED_RUNS.get(c[0].parent.name, 0), c[1]))
        ]
        # File reads stay off the event loop: a backlog can be large after an outage.
        sessions.extend(await asyncio.to_thread(_load_sessions, ordered))
        result.observations_read = sum(len(s.lines) for s in sessions)

        for session in sessions:
            name = session.processing_path.parent.name
            if name in deferred_this_run:
                # A stuck batch is retried every STUCK_AFTER_FAILED_RUNS-th run,
                # not every run: each retry costs a model call and its later
                # lines wait behind it either way. Settling below keeps them.
                # Its streak already advanced at run start (above), so the
                # cadence moves even on runs this loop never reaches it.
                continue
            lines = session.lines
            position = 0
            while position < len(lines):
                elapsed = time.monotonic() - start
                if elapsed > MAX_PROCESSING_TIME_S:
                    logger.info("Session observer hit time budget, stopping")
                    break
                room = MAX_OBS_PER_TICK - result.observations_sent
                if room <= 0:
                    break
                chunk = lines[position:position + min(MAX_OBS_PER_LLM_CALL, room)]
                observations = []
                invalid = 0
                for raw in chunk:
                    try:
                        obs = json.loads(raw)
                    except json.JSONDecodeError:
                        obs = None
                    if isinstance(obs, dict):
                        observations.append(obs)
                    else:  # unreadable, or JSON that is not an observation
                        invalid += 1
                if observations and not await _send_batch(
                    observations, session.session_id, store=store, router=router,
                    result=result, timeout_s=MAX_PROCESSING_TIME_S - elapsed,
                    attempt_limit_s=settings.attempt_timeout_s,
                    deadline=start + MAX_PROCESSING_TIME_S,
                ):
                    # Keep this session's batch for a later run and move on: one
                    # batch that keeps failing must not hold up other sessions.
                    # Its invalid lines are counted when the chunk is settled,
                    # not here, so a kept chunk is not counted twice.
                    failed_sessions += 1
                    _FAILED_RUNS[name] = _FAILED_RUNS.get(name, 0) + 1
                    break
                # The chunk is settled: sent, or dropped whole when nothing in
                # it was an observation. Count its invalid lines once, now.
                result.invalid_lines += invalid
                position += len(chunk)
                result.observations_sent += len(observations)
                sent_upto[session.processing_path] = position
                _FAILED_RUNS.pop(name, None)
            if (
                failed_sessions >= 2
                or time.monotonic() - start > MAX_PROCESSING_TIME_S
                or result.observations_sent >= MAX_OBS_PER_TICK
            ):
                break  # two sessions failed: the provider is down; or out of budget
    finally:
        # Settle every session read, also on cancellation, off the event loop
        # (file lock, fsync, unlink). Shielded: a cancel arriving now lets the
        # settlement finish in its thread instead of leaving files half-moved.
        result.observations_kept += await asyncio.shield(
            asyncio.to_thread(_settle_all, sessions, dict(sent_upto), processing_files)
        )

    result.files_processed = len(sessions)
    result.elapsed_s = time.monotonic() - start
    logger.info(
        "Session observer: read %d, sent %d, kept %d, invalid %d; %d notes stored, "
        "%d LLM calls, %d errors (%.1fs)",
        result.observations_read, result.observations_sent, result.observations_kept,
        result.invalid_lines, result.notes_stored, result.llm_calls, result.errors,
        result.elapsed_s,
    )
    return result


@dataclass
class _Session:
    processing_path: Path  # the hook's file, renamed for this run (may not exist)
    session_id: str
    lines: list[str]  # backlog + snapshot, in stamp order
    snapshot: int  # lines read from the renamed hook file (late appends follow them)


def _load_sessions(paths: list[Path]) -> list[_Session]:
    """Load each session's waiting lines; one that cannot be read now is
    skipped and its files are left as they are."""
    return [s for s in map(_load_session, paths) if s is not None]


def _settle_all(
    sessions: list[_Session],
    sent_upto: dict[Path, int],
    processing_files: list[tuple[Path, Path]],
) -> int:
    """Settle every session read, then put back anything still not settled
    (an unreadable file) where the hook writes. Returns the lines kept."""
    total = 0
    try:
        for session in sessions:
            try:
                kept = _settle(session, sent_upto.get(session.processing_path, 0))
            except (OSError, ValueError):
                logger.warning("Failed to settle %s", session.processing_path, exc_info=True)
                continue
            total += kept
            if kept >= BACKLOG_WARN_LINES:
                logger.warning(
                    "Session observer backlog: %d lines kept for session %s",
                    kept, session.processing_path.parent.name,
                )
    finally:
        _restore_processing_files(processing_files)
    return total


def _fold_all_stranded(obs_files: list[Path]) -> set[Path]:
    """Fold every stranded ``.processing`` file; return the hook files whose
    fold failed (they are not renamed).

    The fold runs whether or not the hook's live file exists: a fresh leftover
    from a crashed run holds lines nothing else has, and a later rename must
    never replace them.
    """
    blocked: set[Path] = set()
    for obs_file in obs_files:
        processing_path = obs_file.with_suffix(".jsonl.processing")
        if processing_path.exists() and not _fold_stranded(processing_path):
            blocked.add(obs_file)
    return blocked


def _rename_no_replace(src: Path, dst: Path) -> bool:
    """Move ``src`` to ``dst`` without ever replacing an existing ``dst``.

    ``os.rename`` replaces its target, so a snapshot that appeared after the
    fold would lose the lines only it holds. A hard link refuses an existing
    target atomically (the same reservation idiom as ``atomic_write_text``);
    the source name is dropped afterwards.
    """
    try:
        os.link(src, dst)
    except FileExistsError:
        return False  # the snapshot is there: leave both alone
    except OSError:
        # A filesystem without hard links: fall back to a guarded rename.
        if dst.exists():
            return False
        try:
            os.rename(src, dst)
        except OSError:
            return False
        return True
    try:
        os.unlink(src)
    except OSError:
        # Leave neither name claimed: the next run folds the snapshot back
        # into the backlog (deduplicated) and retries the rename.
        logger.warning("Failed to remove %s after linking %s", src, dst, exc_info=True)
        with contextlib.suppress(OSError):
            os.unlink(dst)
        return False
    return True


def _fold_stranded(processing_path: Path) -> bool:
    """Move a stranded ``.processing`` file's lines into the session's backlog,
    nothing marked sent; True when the file is gone afterwards."""
    session = _load_session(processing_path)
    if session is None:
        return False
    try:
        _settle(session, 0)
    except (OSError, ValueError):
        logger.warning("Failed to fold stranded %s", processing_path, exc_info=True)
        return False
    return not processing_path.exists()


def _load_session(processing_path: Path) -> _Session | None:
    backlog = processing_path.with_name(BACKLOG_NAME)
    waiting = _read_lines(backlog) if backlog.exists() else []
    fresh = _read_lines(processing_path) if processing_path.exists() else []
    if waiting is None or fresh is None:
        return None
    # A line already in the backlog is not taken again: a run that died after
    # writing the backlog and before removing the hook's renamed file left both.
    seen = set(waiting)
    lines = sorted(waiting + [line for line in fresh if line not in seen], key=_line_ts)
    return _Session(processing_path, _session_id(processing_path, lines), lines, len(fresh))


def _settle(session: _Session, sent: int) -> int:
    """Move everything not sent to the session's backlog; return how many lines.

    The hook opens its file and then takes an exclusive flock to append, so a
    hook that opened the file before this run renamed it can still append to the
    renamed file. Taking the same lock and re-reading picks those lines up; the
    renamed file is removed while the lock is held.
    """
    import fcntl

    from genesis.util.atomic import atomic_write_text

    rest = session.lines[sent:]
    backlog = session.processing_path.with_name(BACKLOG_NAME)
    path = session.processing_path
    if not path.exists():
        if sent or session.snapshot:  # else nothing sent, nothing new: the file is already this
            _write_backlog(backlog, rest, atomic_write_text)
        return len(rest)
    with open(path, encoding="utf-8", errors="replace") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            now = [line.rstrip("\n") for line in f if line.strip()]
            rest = sorted(rest + now[session.snapshot:], key=_line_ts)
            _write_backlog(backlog, rest, atomic_write_text)
            path.unlink(missing_ok=True)
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
    return len(rest)


def _write_backlog(backlog: Path, lines: list[str], atomic_write_text) -> None:
    if lines:
        atomic_write_text(backlog, "\n".join(lines) + "\n", encoding="utf-8")
    else:
        backlog.unlink(missing_ok=True)


_OUTCOMES = frozenset({"completed", "attempted", "observed"})
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# A sentence that says a pull request ("PR", "pull request", ".../pull/N", "#N"
# but not "issue #N" or an issue link such as "fixes #N") was merged or closed
# claims its state: the note's claims must cover every PR it names, with a
# matching action, or the note is marked unconfirmed.
_MERGED_RE = re.compile(
    r"\b(?:squash-|rebase-)?merged\b|\blanded\b|\bshipped\b"
    r"|\bmerge\s+(?:of\s+\S+(?:\s+\S+)?\s+)?(?:was\s+|is\s+|has\s+been\s+)?"
    r"(?:completed?|succeeded|successful(?:ly)?|done|finished)\b",
    re.IGNORECASE,
)
_CLOSED_RE = re.compile(r"\bclosed\b", re.IGNORECASE)
# Not a state claim: a negation or future ("not merged", "to be merged"), or a
# base branch merged into a PR branch to update it ("merged main into ...").
_NOT_A_CLAIM_RE = re.compile(
    r"\b(?:not|never|yet to be|to be|will be|ready to be|once|until)\s+(?:been\s+)?"
    r"(?:merged|closed|landed|shipped)\b"
    r"|\bmerged\s+(?:main|master|origin/main|origin/master|upstream)\s+into\b",
    re.IGNORECASE,
)
_HASH_REF = r"(?<!issue )(?<!fixes )(?<!closes )(?<!resolves )#"
_PR_MENTION_RE = re.compile(
    rf"\bPRs?\b|\bpull[ -]requests?\b|/pull/\d|{_HASH_REF}\d", re.IGNORECASE
)
# Every number a sentence names as a pull request, lists included
# ("PRs 5391, 5392, and 5393", "PR #1 & #2", "#5391 and 5392", "PRs (1, 2)").
# A bare space is not a separator, so a date after a number is not read as one.
_LIST_SEP = r"(?:\s*,\s*(?:and\s+|&\s*)?|\s+and\s+|\s*[&/+]\s*)"
_NUM_LIST = rf"#?\d{{1,7}}(?:{_LIST_SEP}#?\d{{1,7}})*"
_REPO = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
# Each alternative names its pull requests and, where the form carries it, their
# repository: "PR(s) <list>", a github.com/<repo>/pull/N URL, a bare /pull/N,
# "<repo>#N", or "#<list>".
_PR_LIST_RE = re.compile(
    rf"(?:\bPRs?|\bpull[ -]requests?)\s*\(?\s*(?P<words>{_NUM_LIST})\b"
    rf"|github\.com/(?P<urlrepo>{_REPO})/pull/(?P<url>\d{{1,7}})\b"
    rf"|/pull/(?P<pull>\d{{1,7}})\b"
    rf"|(?<![\w./-])(?P<hashrepo>{_REPO})#(?P<repohash>{_NUM_LIST})\b"
    rf"|{_HASH_REF}(?P<hash>{_NUM_LIST})\b",
    re.IGNORECASE,
)
# A list's repository from the words around it: "PR #5 in owner/name" after it,
# or "owner/name PR #5" right before it.
_REPO_AFTER_RE = re.compile(rf"\s+(?:in|on|of|from|to|at)\s+({_REPO})(?![\w/-])", re.IGNORECASE)
_REPO_BEFORE_RE = re.compile(rf"(?<![\w./-])({_REPO})\s+$")
# A merge the forge records a little after the last recorded activity is still it.
_CLOCK_SLACK_S = 120.0
# The hook stamps a tool call when it ends and a Bash call runs at most this long,
# so the batch's activity began at most this long before its first stamp.
_MAX_COMMAND_S = 600.0


def _outcome(value: object) -> str:
    """The model's outcome, or ``observed`` (the weaker claim) when missing or unknown."""
    text = str(value or "").strip().lower()
    return text if text in _OUTCOMES else "observed"


def _claims(value: object) -> list[tuple[int, str | None, str]] | None:
    """The note's ``claims`` as (pr, repo or None, action); [] when it has none,
    None when any entry is malformed (the note then cannot keep ``completed``)."""
    if value is None:
        return []
    if not isinstance(value, list):
        return None
    claims = []
    for item in value:
        if not isinstance(item, dict):
            return None
        pr, repo, action = item.get("pr"), item.get("repo"), item.get("action")
        if (
            type(pr) is not int
            or pr <= 0
            or action not in ("merged", "closed")
            or not (repo is None or (isinstance(repo, str) and _REPO_RE.fullmatch(repo)))
        ):
            return None
        claims.append((pr, repo, action))
    return claims


def _pr_numbers(sentence: str) -> list[tuple[int, int, str | None]]:
    """(number, position, repository or None) for every pull request the sentence
    names. The repository is the one its own form carries ("owner/name#N", a pull
    URL), else one the words around a list name ("in owner/name", "owner/name PR"),
    else None: the configured repository."""
    found: list[tuple[int, int, str | None]] = []
    for m in _PR_LIST_RE.finditer(sentence):
        group = next(g for g in ("words", "url", "pull", "repohash", "hash") if m.group(g))
        repo = m.group("urlrepo") or m.group("hashrepo")
        if group in ("words", "hash"):
            after = _REPO_AFTER_RE.match(sentence, m.end())
            before = _REPO_BEFORE_RE.search(sentence[: m.start()])
            repo = (after or before).group(1).rstrip(".") if (after or before) else None
        for d in re.finditer(r"\d{1,7}", m.group(group)):
            found.append((int(d.group()), m.start(group) + d.start(), repo))
    return found


def _unclaimed_in_prose(note: SessionNote, default_repo: str | None = None) -> bool:
    """A sentence of the note says a pull request was merged or closed and the
    claims do not cover it. Each PR number is bound by every state word between
    it and its neighbouring PR numbers (a list member with no word of its own by
    every word before it, else by every word in the sentence): if any is "merged"
    it needs a ``merged`` claim, else a ``merged`` or ``closed`` claim (a merged
    PR is closed). The claim must also be on the PR's own repository
    (``_pr_numbers``; a null claim and an unnamed repository both mean
    ``default_repo``), so a claim cannot be pointed at another repository's
    same-numbered pull request. A state sentence naming no number needs a claim
    of its strictest kind."""

    def key(repo: str | None) -> str:
        return (repo or default_repo or "").lower()

    claims = note.claims or []
    for s in re.split(r"[.!?;]\s|\n", f"{note.title}\n{note.narrative}"):
        text = _NOT_A_CLAIM_RE.sub(" ", s)
        states = [(m.start(), "merged") for m in _MERGED_RE.finditer(text)]
        states += [(m.start(), "closed") for m in _CLOSED_RE.finditer(text)]
        if not states or not _PR_MENTION_RE.search(text):
            continue
        numbers = _pr_numbers(text)
        if not numbers:
            strict = any(kind == "merged" for _at, kind in states)
            allowed = {"merged"} if strict else {"merged", "closed"}
            if not any(action in allowed for _pr, _repo, action in claims):
                return True
            continue
        numbers.sort(key=lambda nar: nar[1])
        for i, (n, at, repo) in enumerate(numbers):
            prev = numbers[i - 1][1] if i else -1
            upto = numbers[i + 1][1] if i + 1 < len(numbers) else len(text)
            # Every state word between this PR and its neighbours binds it; a
            # list member with no word of its own takes every word before it.
            kinds = {kind for pos, kind in states if prev < pos < upto}
            if not kinds:
                kinds = {kind for pos, kind in states if pos < at} or {kind for _p, kind in states}
            allowed = {"merged"} if "merged" in kinds else {"merged", "closed"}
            if not any(
                pr == n and action in allowed and key(crepo) == key(repo)
                for pr, crepo, action in claims
            ):
                return True
    return False


def _batch_window(observations: list[dict]) -> tuple[float, float] | None:
    """The time the batch's recorded activity spans, widened for a command's run
    time before the first stamp and the forge's clock after the last (capped at
    now): (start, end), or None when no observation carries a usable stamp."""
    stamps = [
        ts
        for obs in observations
        if isinstance(ts := obs.get("ts"), (int, float))
        and not isinstance(ts, bool)
        and math.isfinite(ts)
    ]
    if not stamps:
        return None
    start = min(stamps) - _MAX_COMMAND_S - _CLOCK_SLACK_S
    end = min(max(stamps), time.time()) + _CLOCK_SLACK_S
    return start, end


async def _claims_verdict(
    note: SessionNote,
    window: tuple[float, float] | None,
    deadline: float | None = None,
) -> str | None:
    """What the note's merge/close statements amount to: ``confirmed``,
    ``earlier``, ``unconfirmed``, or None when the note makes none.

    A claim (pr, repo, action) is on the configured repository (null means that)
    and GitHub (``gh pr view``) shows the pull request MERGED with ``mergedAt``
    (for ``merged``) or CLOSED with ``closedAt`` and no ``mergedAt`` (for
    ``closed``). Where that time falls against the batch's window
    (``_batch_window``) decides it: inside, the transition happened while the
    session's recorded activity ran (``confirmed``); before it, the statement is
    true but the transition predates this activity (``earlier``: the note is not
    kept ``completed``, and is not marked either); after it, the note said so
    before it was so (``unconfirmed``). No shell text is read: whoever made the
    transition, the statement about the pull request is then true.

    ``unconfirmed`` also for: a claim on another repository; a malformed claim
    list on a ``completed`` note; a sentence saying a pull request was merged or
    closed that the claims do not cover; a batch with no usable timestamp; a
    pull request GitHub does not show in the claimed state; the forge
    unreachable or its answer unreadable; no run budget left to ask
    (``deadline``, a ``time.monotonic()`` value).
    """
    from genesis.env import github_public_repo, github_user

    default_repo = f"{github_user()}/{github_public_repo()}"
    if note.claims is None:
        if note.outcome == "completed" or _unclaimed_in_prose(note, default_repo):
            return "unconfirmed"
        return None
    if _unclaimed_in_prose(note, default_repo):
        return "unconfirmed"
    if not note.claims:
        return None
    # Only the configured repository is confirmed. Which repository a note means
    # is read from its prose, and prose has no end of phrasings, so a claim on
    # any other repository fails closed rather than being asked about.
    if any(repo and repo.lower() != default_repo.lower() for _pr, repo, _a in note.claims):
        return "unconfirmed"
    if window is None:
        return "unconfirmed"
    from genesis.recon.gh_cli import run_gh_checked

    start, end = window
    earlier = False
    for number, _claim_repo, action in note.claims:
        timeout = 15.0
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                return "unconfirmed"
        ok, out = await run_gh_checked(
            "gh",
            "pr",
            "view",
            str(number),
            f"--repo={default_repo}",
            "--json",
            "state,mergedAt,closedAt",
            timeout=timeout,
        )
        if not ok:
            return "unconfirmed"
        try:
            pr = json.loads(out or "{}")
            state = str(pr.get("state") or "").upper()
            if action == "merged":
                when = pr.get("mergedAt") if state == "MERGED" else None
            else:
                when = pr.get("closedAt") if state == "CLOSED" and not pr.get("mergedAt") else None
            at = _epoch(when) if when else None
        except (ValueError, TypeError, AttributeError):
            return "unconfirmed"
        if at is None or at > end:
            return "unconfirmed"
        if at < start:
            earlier = True
    return "earlier" if earlier else "confirmed"


def _epoch(iso: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _session_id(processing_path: Path, lines: list[str]) -> str:
    """The session a file belongs to: the hook writes one file per session,
    at ``sessions/<session_id>/tool_observations.jsonl``, and stamps each line."""
    for raw in lines[:5]:
        try:
            sid = json.loads(raw).get("session_id")
        except (json.JSONDecodeError, AttributeError):
            continue
        if isinstance(sid, str) and sid:
            return sid
    return processing_path.parent.name


async def _send_batch(
    observations: list[dict],
    session_id: str,
    *,
    store: MemoryStore,
    router: Router,
    result: ProcessingResult,
    timeout_s: float | None = None,
    attempt_limit_s: float,
    deadline: float | None = None,
) -> bool:
    """One model call over one session's observations; store its notes.

    ``timeout_s`` bounds the call by the run's remaining budget, so one slow
    call cannot outlive the run and make the next dispatch skip. Inside it,
    each provider attempt is cut off by the delegate itself after at most
    ``attempt_limit_s`` (the ``attempt_timeout_s`` setting), less when little
    of the run is left, so the router still records that provider's breaker
    failure and advances the chain to a fallback within the run (see
    ``_attempt_timeout_seconds`` and the ``session_observer`` retry profile).
    ``deadline`` (a ``time.monotonic()`` value) bounds the forge checks of the
    notes' claims.
    False when the call did not succeed, ran out of time, or its reply was not
    the asked-for JSON, so the caller keeps the batch. That kept batch, in the
    session's backlog file, is the only retry path: the call asks the router
    not to dead-letter an exhausted chain, which would store the same batch a
    second time.
    A note that fails to store is counted and skipped: the call itself
    succeeded, so re-sending the batch would repeat the notes that did store.
    """
    prompt = OBSERVER_PROMPT.replace(
        "{observations_text}", _format_observations_for_prompt(observations)
    )
    try:
        async with asyncio.timeout(timeout_s):
            # 21_session_observer — session-observer-driven memory writes.
            response = await router.route_call(
                call_site_id="21_session_observer",
                messages=[{"role": "user", "content": prompt}],
                timeout=_attempt_timeout_seconds(timeout_s, attempt_limit_s),
                suppress_dead_letter=True,
            )
    except TimeoutError:
        # Cut off by the run's budget, not by the provider: keep the batch.
        logger.warning("Session observer LLM call hit the run's time budget")
        result.errors += 1
        return False
    except Exception:
        logger.warning("Session observer LLM call raised", exc_info=True)
        result.errors += 1
        return False
    result.llm_calls += 1
    if not response.success:
        logger.warning("Session observer LLM call failed: %s", response.error)
        result.errors += 1
        return False

    try:
        notes = _parse_notes(response.content)
    except Exception:
        # A malformed reply keeps the batch for a later run, like a failed call.
        logger.warning("Session observer could not parse a reply", exc_info=True)
        result.errors += 1
        return False
    result.notes_extracted += len(notes)
    unconfirmed: set[int] = set()
    window = _batch_window(observations)
    for note in notes:
        # Every note is checked: one tagged observed or attempted whose text
        # still says a pull request merged or closed gets the marker too. A
        # transition that predates the batch is true, so it is not marked, but
        # it is not this batch's doing either, so the note is not kept completed.
        verdict = await _claims_verdict(note, window, deadline)
        if verdict == "unconfirmed":
            unconfirmed.add(id(note))
        if verdict in ("unconfirmed", "earlier") and note.outcome == "completed":
            note.outcome = "observed"
    for note in notes:
        try:
            if id(note) in unconfirmed:
                marker = "[unconfirmed] "  # the text claims more than the batch shows
            elif note.outcome == "attempted":
                marker = "[attempted] "
            else:
                marker = ""
            content = f"[{note.note_type}] {marker}{note.title}\n{note.narrative}"
            tags = ["session_note", note.note_type, f"outcome:{note.outcome}"]
            tags.extend(note.concepts[:3])
            await store.store(
                content=content,
                source="session_observer",
                memory_type="episodic",
                tags=tags,
                confidence=0.6,
                source_pipeline="session_observer",
                wing=_infer_wing_from_files(note.files),
                # Traceable to its session, and marked as the observer's
                # inference rather than a verified record.
                source_session_id=session_id,
                assertion_provenance="self_inference",
                memory_class="fact",
            )
            result.notes_stored += 1
        except Exception:
            logger.warning("Failed to store session note: %s", note.title, exc_info=True)
            result.errors += 1
    return True


def _read_lines(path: Path) -> list[str] | None:
    """Every non-empty line of a file, as written; None when it cannot be read
    (the caller then leaves the file untouched rather than settling it as empty)."""
    try:
        with open(path, encoding="utf-8") as f:
            return [line.rstrip("\n") for line in f if line.strip()]
    except (OSError, UnicodeDecodeError):
        logger.warning("Failed to read observations from %s", path, exc_info=True)
        return None


def _line_ts(raw: str) -> float:
    """The hook's timestamp on a line (lines restored after newer ones sort back
    into order); a line without one sorts last, keeping its relative place."""
    try:
        ts = json.loads(raw).get("ts")
    except (json.JSONDecodeError, AttributeError):
        return float("inf")
    return float(ts) if isinstance(ts, (int, float)) else float("inf")


def _recover_stale_processing_files() -> None:
    """Restore .processing files stranded by a crash/restart mid-tick.

    Fail-open: scan errors are swallowed — recovery must never break the
    tick. Freshness guard: a file younger than STALE_PROCESSING_AGE_S may
    belong to the current (single-flight) run and is left alone.
    """
    sessions_dir = _sessions_dir()
    if not sessions_dir.exists():
        return
    now = time.time()
    stranded: list[tuple[Path, Path]] = []
    for processing_path in sessions_dir.glob("*/tool_observations.jsonl.processing"):
        try:
            if (now - processing_path.stat().st_mtime) < STALE_PROCESSING_AGE_S:
                continue
        except OSError:
            continue
        original = processing_path.parent / "tool_observations.jsonl"
        stranded.append((original, processing_path))
    if stranded:
        logger.info("Recovering %d crash-stranded .processing file(s)", len(stranded))
        _restore_processing_files(stranded)


def _restore_processing_files(processing_files: list[tuple[Path, Path]]) -> None:
    """Restore leftover `.processing` files to their EXACT original path.

    The original path MUST come from the rename tuple, never be re-derived
    via `processing_path.with_suffix(".jsonl")`: with_suffix replaces only
    the LAST suffix, so `tool_observations.jsonl.processing` became
    `tool_observations.jsonl.jsonl` — a name `_find_observation_files` never
    scans, silently orphaning every restored file (108 orphans found on
    disk, 2026-07-13).

    A snapshot that is not UTF-8 is never merged into the hook's file: it is
    kept beside it under a quarantine name, with its location logged, so one
    bad leftover cannot make the session's file unreadable on every later run.
    """
    for original, processing_path in processing_files:
        if not processing_path.exists():
            continue
        try:
            # A crash between _rename_no_replace's link and its unlink of
            # the source leaves both names on the SAME inode: the snapshot
            # name is redundant, not a second copy. Appending it to the
            # original would append the file to itself and double every
            # line — drop only the snapshot name.
            if original.exists() and os.path.samefile(original, processing_path):
                processing_path.unlink(missing_ok=True)
                continue
            data = processing_path.read_bytes()
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                quarantine = processing_path.with_name(processing_path.name + ".undecodable")
                suffix = 0
                while quarantine.exists():
                    suffix += 1
                    quarantine = processing_path.with_name(
                        f"{processing_path.name}.undecodable.{suffix}"
                    )
                os.replace(processing_path, quarantine)
                logger.warning(
                    "Unreadable observations snapshot kept at %s; session %s continues",
                    quarantine, original.parent.name,
                )
                continue
            if original.exists():
                # Original was recreated by hook — append our unprocessed
                # data to the new file. Bytes, not text: the exact content is
                # moved and can never abort the run for every other session.
                with open(original, "ab") as dst:
                    dst.write(data)
                processing_path.unlink(missing_ok=True)
            else:
                os.rename(processing_path, original)
        except (OSError, ValueError):
            logger.warning("Failed to restore %s", processing_path, exc_info=True)


def _cleanup_stale_files(files: list[Path]) -> None:
    """Remove .done files older than STALE_FILE_AGE_S."""
    now = time.time()
    for obs_file in files:
        done_file = obs_file.with_suffix(".jsonl.done")
        try:
            if done_file.exists() and (now - done_file.stat().st_mtime) > STALE_FILE_AGE_S:
                done_file.unlink()
        except OSError:
            pass
