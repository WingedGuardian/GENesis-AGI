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
import os
import re
import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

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
# Per-attempt timeout for one provider try of an observer call, passed to
# route_call, where the delegate applies it as its hard timeout (the desk
# lane passes one the same way). Sized with the `session_observer` retry
# profile in model_routing.yaml (max_retries: 0, max_total_s: 150): the
# 5-provider chain at one 30s attempt each is 150s, inside the 240s run
# budget, so a cut-off provider returns as a timeout failure — the router
# records its breaker failure and advances to the next provider — instead
# of the run budget's outer timeout cancelling route_call mid-retry, which
# records nothing and restarts at the same provider on the next run. The
# outer timeout in _send_batch still bounds the whole call by what is left
# of the run.
#
# That sizing only holds at the START of a run, though: a later batch may
# begin with only seconds left, and a fixed 30s attempt would be cancelled
# by the outer timeout before the delegate could return its timeout
# result. _attempt_timeout_seconds therefore allocates each attempt from
# what is actually left (see there); the outer timeout remains the
# backstop that keeps the whole call inside the run.
_PER_ATTEMPT_TIMEOUT_SECONDS = 30.0


def _attempt_timeout_seconds(remaining_s: float | None) -> float:
    """One provider attempt's timeout, allocated from the remaining budget.

    At most ``_PER_ATTEMPT_TIMEOUT_SECONDS``, and at most half of what is
    left of the run: the other half is reserved for the fallback attempt
    (and for the router to record the cut-off provider's breaker failure
    on its way there). A batch starting near the end of the run thus gets
    a shorter attempt that still times out *inside* route_call — recorded,
    chain advanced — instead of being cancelled from outside it, which
    records nothing and retries the same slow provider first next run.
    Unbounded (None) keeps the plain per-attempt cap.
    """
    if remaining_s is None:
        return _PER_ATTEMPT_TIMEOUT_SECONDS
    return max(0.0, min(_PER_ATTEMPT_TIMEOUT_SECONDS, remaining_s / 2))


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
_ACTIONS = {"merge": "merged", "close": "closed"}
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# A sentence saying "merged", "closed", "landed" or "shipped" beside a pull
# request ("PR", "pull request", ".../pull/N", "#N" but not "issue #N" or an
# issue link such as "fixes #N", "closes #N", "resolves #N") claims its state:
# the note's claims must cover it, or the note is not kept.
_PAST_STATE_RE = re.compile(r"\b(?:merged|closed|landed|shipped)\b", re.IGNORECASE)
_HASH_REF = r"(?<!issue )(?<!fixes )(?<!closes )(?<!resolves )#"
_PR_MENTION_RE = re.compile(
    rf"\bPRs?\b|\bpull[ -]requests?\b|/pull/\d|{_HASH_REF}\d", re.IGNORECASE
)
_PR_NUMBER_RE = re.compile(
    rf"(?:\bPRs?\s*#?\s*|\bpull[ -]requests?\s*#?\s*|/pull/|{_HASH_REF})(\d{{1,7}})\b",
    re.IGNORECASE,
)
# A command whose recorded output says it did nothing or failed is not the
# evidence: an already merged/closed pull request, a refused merge, a gh error.
_FAILED_OUTPUT_RE = re.compile(
    r"\balready\s+(?:been\s+)?(?:merged|closed)\b|\bnot mergeable\b|GraphQL:|HTTP [45]\d\d"
    r"|\bfailed to (?:merge|close)\b|\"interrupted\": true",
    re.IGNORECASE,
)
_HEREDOC_RE = re.compile(r"(?<!<)<<-?\s*(['\"]?)([A-Za-z_][\w.-]*)\1")
_SEPARATOR_CHARS = frozenset(";&|\n")
# gh pr merge/close options that take a value, so the value is not read as the PR.
_GH_VALUE_FLAGS = frozenset(
    {
        "-R",
        "--repo",
        "-b",
        "--body",
        "-F",
        "--body-file",
        "-t",
        "--subject",
        "-A",
        "--author-email",
        "--match-head-commit",
        "-c",
        "--comment",
    }
)
# A merge the forge records a little after the command's observation is still it.
_CLOCK_SLACK_S = 120.0
# The hook stamps a command when it ends and a Bash call runs at most this long,
# so a state reached before the command could have started was not its doing.
_MAX_COMMAND_S = 600.0


@dataclass(frozen=True)
class _StateCommand:
    action: str  # "merged" or "closed"
    repo: str | None  # its own URL, --repo or -R; None means the configured repo
    ts: float | None  # when the hook recorded it
    failed: bool  # its output says it did nothing or failed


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


class _ShellText:
    """A command's characters for shlex. A comment is skipped up to its newline,
    which is left to end the command like any other newline outside quotes."""

    def __init__(self, text: str) -> None:
        self.text, self.at = text, 0

    def read(self, n: int = 1) -> str:
        chunk = self.text[self.at : self.at + n]
        self.at += len(chunk)
        return chunk

    def readline(self) -> str:
        end = self.text.find("\n", self.at)
        self.at = len(self.text) if end < 0 else end
        return ""


def _without_heredoc_bodies(command: str) -> str:
    """The command with each heredoc's body and terminator line removed: that
    text is input to a command, not a command."""
    kept: list[str] = []
    ends: list[str] = []
    for line in command.split("\n"):
        if ends:
            if line.lstrip("\t") == ends[0]:
                ends.pop(0)
            continue
        kept.append(line)
        ends.extend(m.group(2) for m in _HEREDOC_RE.finditer(line))
    return "\n".join(kept)


def _simple_commands(command: str) -> list[list[str]]:
    """The argv of each command a shell would run from ``command``: split on
    ``; & | && ||`` and on newlines outside quotes, quotes spanning lines,
    comments and heredoc bodies dropped. A command the hook cut mid-quote keeps
    the words before the cut."""
    text = _without_heredoc_bodies(command.replace("\\\n", ""))
    lex = shlex.shlex(_ShellText(text), posix=True, punctuation_chars=";&|\n")
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    commands: list[list[str]] = [[]]
    with contextlib.suppress(ValueError):
        for tok in iter(lex.get_token, None):
            if tok and set(tok) <= _SEPARATOR_CHARS:
                commands.append([])
            else:
                commands[-1].append(tok)
    return [argv for argv in commands if argv]


def _gh_state_command(argv: list[str]) -> tuple[str, str | None, int] | None:
    """(action, repo, number) for one ``gh pr merge|close`` command, or None for
    another command or one that names its pull request some other way (a branch)."""
    if argv[:2] != ["gh", "pr"] or len(argv) < 3 or argv[2] not in _ACTIONS:
        return None
    flag_repo: str | None = None
    url_repo: str | None = None
    number: int | None = None
    i = 3
    while i < len(argv):
        tok = argv[i]
        if tok in ("--repo", "-R") and i + 1 < len(argv):
            flag_repo = argv[i + 1]
        elif tok.startswith("--repo="):
            flag_repo = tok.split("=", 1)[1]
        elif tok.startswith("-R") and len(tok) > 2:
            flag_repo = tok[2:]
        if tok in _GH_VALUE_FLAGS:
            i += 2  # its value is not the pull request
            continue
        if number is None and not tok.startswith("-"):
            url = re.match(r"(?:https?://)?(?:www\.)?github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", tok)
            if url:
                url_repo, number = url.group(1), int(url.group(2))
            elif tok.lstrip("#").isdigit():
                number = int(tok.lstrip("#"))
        i += 1
    if number is None:
        return None
    # gh acts on a URL's repository whatever --repo says.
    return _ACTIONS[argv[2]], url_repo or flag_repo, number


def _state_commands(observations: list[dict]) -> dict[int, list[_StateCommand]]:
    """PR number -> every ``gh pr merge|close`` command this batch ran for it,
    each marked failed when its observation's output says so."""
    found: dict[int, list[_StateCommand]] = {}
    for obs in observations:
        if obs.get("tool_name") != "Bash":
            continue
        command = str((obs.get("key_info") or {}).get("command") or "")
        ts = obs.get("ts") if isinstance(obs.get("ts"), (int, float)) else None
        failed = bool(_FAILED_OUTPUT_RE.search(str(obs.get("output_summary") or "")))
        for argv in _simple_commands(command):
            parsed = _gh_state_command(argv)
            if parsed:
                action, repo, number = parsed
                found.setdefault(number, []).append(_StateCommand(action, repo, ts, failed))
    return found


def _unclaimed_in_prose(note: SessionNote) -> bool:
    """A sentence of the note says a pull request was merged/closed/landed/shipped
    and the claims do not cover it: there are none, or it names a number that is
    not among them."""
    claimed = {pr for pr, _repo, _action in note.claims or ()}
    for s in re.split(r"[.!?;]\s|\n", f"{note.title}\n{note.narrative}"):
        if _PAST_STATE_RE.search(s) and _PR_MENTION_RE.search(s) and (
            not claimed or {int(n) for n in _PR_NUMBER_RE.findall(s)} - claimed
        ):
            return True
    return False


async def _checked_outcome(
    note: SessionNote, observations: list[dict], deadline: float | None = None
) -> str:
    """Keep ``completed`` only when every merge/close claim the model listed for
    the note is confirmed.

    A claim (pr, repo, action) is confirmed when this batch ran ``gh pr merge``
    (for ``merged``) or ``gh pr close`` (for ``closed``) for that pull request
    in that repository, the command's recorded output does not say it was
    already merged/closed or failed, and the forge (``gh pr view``) shows
    ``mergedAt`` (or, for a close, ``closedAt`` and no ``mergedAt``) inside the
    command's window: from ``_MAX_COMMAND_S + _CLOCK_SLACK_S`` before the hook
    recorded it to ``_CLOCK_SLACK_S`` after. The claim's repository (null: the
    configured one) must be the command's own (its URL, --repo or -R, else the
    configured one).

    Stored as ``observed`` instead: a malformed claim list; a sentence saying a
    pull request was merged/closed/landed/shipped that the claims do not cover
    (no claims, or a number not among them); any claim unconfirmed,
    the forge unreachable or no run budget left to ask (``deadline``, a
    ``time.monotonic()`` value). A note with no claims and no such sentence
    (an edit, a merge conflict fixed) is unchanged.
    """
    if note.claims is None or _unclaimed_in_prose(note):
        return "observed"
    if not note.claims:
        return note.outcome
    from genesis.env import github_public_repo, github_user
    from genesis.recon.gh_cli import run_gh_checked

    default_repo = f"{github_user()}/{github_public_repo()}"
    ran = _state_commands(observations)
    for number, claim_repo, action in note.claims:
        targets: dict[str, list[_StateCommand]] = {}
        for c in ran.get(number, ()):
            repo = c.repo or default_repo
            if c.action == action and not c.failed and (
                (claim_repo or default_repo).lower() == repo.lower()
            ):
                targets.setdefault(repo, []).append(c)
        if not targets:
            return "observed"
        confirmed = False
        for repo, commands in targets.items():
            timeout = 15.0
            if deadline is not None:
                timeout = min(timeout, deadline - time.monotonic())
                if timeout <= 0:
                    return "observed"
            ok, out = await run_gh_checked(
                "gh",
                "pr",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "state,mergedAt,closedAt",
                timeout=timeout,
            )
            if not ok:
                return "observed"
            try:
                pr = json.loads(out or "{}")
                when = (
                    pr.get("mergedAt")
                    if action == "merged"
                    else (None if pr.get("mergedAt") else pr.get("closedAt"))
                )
                at = _epoch(when) if when else None
            except (ValueError, TypeError, AttributeError):
                return "observed"
            confirmed = (
                confirmed
                or at is not None
                and any(
                    c.ts is not None
                    and c.ts - _MAX_COMMAND_S - _CLOCK_SLACK_S <= at <= c.ts + _CLOCK_SLACK_S
                    for c in commands
                )
            )
        if not confirmed:
            return "observed"
    return note.outcome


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
    deadline: float | None = None,
) -> bool:
    """One model call over one session's observations; store its notes.

    ``timeout_s`` bounds the call by the run's remaining budget, so one slow
    call cannot outlive the run and make the next dispatch skip. Inside it,
    each provider attempt is cut off after the timeout allocated from that
    remaining budget by the delegate itself, so the router still records
    that provider's breaker failure and advances the chain to a fallback
    within the run (see the constant, ``_attempt_timeout_seconds`` and the
    ``session_observer`` retry profile).
    ``deadline`` (a ``time.monotonic()`` value) bounds the forge checks of the
    notes' claims.
    False when the call did not succeed, ran out of time, or its reply was not
    the asked-for JSON, so the caller keeps the batch.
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
                timeout=_attempt_timeout_seconds(timeout_s),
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
    for note in notes:
        if note.outcome == "completed":
            note.outcome = await _checked_outcome(note, observations, deadline)
            if note.outcome != "completed":
                unconfirmed.add(id(note))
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
