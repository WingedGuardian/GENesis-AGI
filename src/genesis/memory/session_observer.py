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
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from genesis.memory.store import MemoryStore
    from genesis.routing.router import Router

logger = logging.getLogger(__name__)

# Processing limits
# Sized to keep up with arrivals (~2,780 observable/day measured 2026-12-09) with
# room for backlog: the run is out-of-band and single-flight (awareness loop), so a
# long run makes the next 5-minute tick skip rather than overlap.
MAX_OBS_PER_TICK = 200  # Observations sent per run
MAX_OBS_PER_LLM_CALL = 15  # Observations to batch per LLM call
MAX_PROCESSING_TIME_S = 240.0  # Budget per run (under the 5-minute tick)
# Files older than this are cleaned up (stale sessions)
STALE_FILE_AGE_S = 7 * 24 * 3600  # 7 days
BACKLOG_WARN_LINES = 300  # kept lines in one session file worth a warning

# A .processing file older than this cannot belong to a live tick (45s budget,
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
  - "narrative": 1-3 sentence description of what happened and why
  - "files": array of file paths involved (deduplicated)
  - "concepts": array of key technical concepts/terms (max 5)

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
      "title": "Fixed memory_recall compact mode filtering",
      "type": "bugfix",
      "narrative": "Wing/room post-retrieval filter was returning too few results because it filtered after limiting. Fixed by over-fetching 3x when filters are active.",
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


@dataclass
class SessionNote:
    """A single extracted session note."""

    title: str
    note_type: str
    narrative: str
    files: list[str] = field(default_factory=list)
    concepts: list[str] = field(default_factory=list)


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
        if obs_file.exists() and obs_file.stat().st_size > 0:
            files.append(obs_file)
    return files


def _format_observations_for_prompt(observations: list[dict]) -> str:
    """Format a batch of observations into readable text for the LLM."""
    lines = []
    for i, obs in enumerate(observations, 1):
        tool = obs.get("tool_name", "?")
        info = obs.get("key_info", {})
        output = obs.get("output_summary", "")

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


def _parse_notes(response_text: str) -> list[SessionNote]:
    """Parse LLM response into SessionNote objects."""
    match = _JSON_BLOCK_RE.search(response_text)
    raw = match.group(1).strip() if match else response_text.strip()

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Failed to parse session observer JSON")
        return []

    if isinstance(data, dict):
        notes_data = data.get("notes", [])
    elif isinstance(data, list):
        notes_data = data
    else:
        return []

    notes = []
    for item in notes_data:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        notes.append(SessionNote(
            title=item.get("title", ""),
            note_type=item.get("type", "discovery"),
            narrative=item.get("narrative", ""),
            files=[str(f) for f in item.get("files", []) if f],
            concepts=[str(c) for c in item.get("concepts", []) if c],
        ))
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
        return result

    # Atomic rename: move each JSONL to .processing so the hook creates
    # a fresh file for new writes.  This prevents race conditions where
    # the hook appends between our read and truncate.
    processing_files: list[tuple[Path, Path]] = []  # (original, processing)
    age: dict[Path, float] = {}
    for obs_file in obs_files:
        processing_path = obs_file.with_suffix(".jsonl.processing")
        try:
            age[processing_path] = obs_file.stat().st_mtime
            os.rename(obs_file, processing_path)
        except OSError:
            # File may have been removed or renamed by another process
            continue
        # rename preserves the source mtime, so an hour-old backlog file
        # would look "stale" to _recover_stale_processing_files the moment
        # it's renamed. Stamp processing start so the guard measures
        # time-since-rename. Best-effort: a missed stamp only matters if
        # the single-flight invariant is ever broken.
        with contextlib.suppress(OSError):
            os.utime(processing_path)
        processing_files.append((obs_file, processing_path))

    if not processing_files:
        _cleanup_stale_files(obs_files)
        return result

    # Per session, least recently written first: send that session's lines, in
    # the order the hook stamped them, in batches until the run's budget (time,
    # or MAX_OBS_PER_TICK sent) runs out. A batch counts as sent only when its
    # model call succeeded, and progress is recorded batch by batch, so every
    # line not sent stays in the file for a later run (the read position):
    # nothing read is discarded, and a cancel never re-sends a sent batch.
    sessions: list[tuple[Path, str, list[str]]] = []
    for _original, processing_path in sorted(
        processing_files, key=lambda pair: age.get(pair[1], 0.0)
    ):
        lines = _read_lines(processing_path)
        if lines is None:
            continue  # unreadable now: left whole for the restore below
        lines.sort(key=_line_ts)
        result.observations_read += len(lines)
        sessions.append((processing_path, _session_id(processing_path, lines), lines))

    sent_upto: dict[Path, int] = {}
    failed_sessions = 0
    try:
        for processing_path, session_id, lines in sessions:
            position = 0
            while position < len(lines):
                if time.monotonic() - start > MAX_PROCESSING_TIME_S:
                    logger.info("Session observer hit time budget, stopping")
                    break
                room = MAX_OBS_PER_TICK - result.observations_sent
                if room <= 0:
                    break
                chunk = lines[position:position + min(MAX_OBS_PER_LLM_CALL, room)]
                observations = []
                for raw in chunk:
                    try:
                        observations.append(json.loads(raw))
                    except json.JSONDecodeError:
                        result.invalid_lines += 1
                if observations and not await _send_batch(
                    observations, session_id, store=store, router=router, result=result
                ):
                    # Keep this session's batch for a later run and move on: one
                    # batch that keeps failing must not hold up other sessions.
                    failed_sessions += 1
                    break
                position += len(chunk)
                result.observations_sent += len(observations)
                sent_upto[processing_path] = position
            if (
                failed_sessions >= 2
                or time.monotonic() - start > MAX_PROCESSING_TIME_S
                or result.observations_sent >= MAX_OBS_PER_TICK
            ):
                break  # two sessions failed: the provider is down; or out of budget
    finally:
        # Settle every file read, also on cancellation: keep exactly the lines
        # not sent; a fully sent file is removed. Then put the remaining
        # `.processing` files back where the hook writes (appending if the hook
        # recreated the file; the next run re-sorts by stamp).
        for processing_path, _sid, lines in sessions:
            rest = lines[sent_upto.get(processing_path, 0):]
            result.observations_kept += len(rest)
            if len(rest) >= BACKLOG_WARN_LINES:
                logger.warning(
                    "Session observer backlog: %d lines kept for session %s",
                    len(rest), processing_path.parent.name,
                )
            try:
                if rest:
                    _rewrite_lines(processing_path, rest)
                else:
                    processing_path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Failed to settle %s", processing_path, exc_info=True)
        _restore_processing_files(processing_files)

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
) -> bool:
    """One model call over one session's observations; store its notes.

    False when the call did not succeed, so the caller keeps the batch.
    A note that fails to store is counted and skipped: the call itself
    succeeded, so re-sending the batch would repeat the notes that did store.
    """
    prompt = OBSERVER_PROMPT.replace(
        "{observations_text}", _format_observations_for_prompt(observations)
    )
    try:
        # 21_session_observer — session-observer-driven memory writes.
        response = await router.route_call(
            call_site_id="21_session_observer",
            messages=[{"role": "user", "content": prompt}],
        )
    except Exception:
        logger.warning("Session observer LLM call raised", exc_info=True)
        result.errors += 1
        return False
    result.llm_calls += 1
    if not response.success:
        logger.warning("Session observer LLM call failed: %s", response.error)
        result.errors += 1
        return False

    notes = _parse_notes(response.content)
    result.notes_extracted += len(notes)
    for note in notes:
        try:
            content = f"[{note.note_type}] {note.title}\n{note.narrative}"
            tags = ["session_note", note.note_type]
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
        with open(path) as f:
            return [line.rstrip("\n") for line in f if line.strip()]
    except OSError:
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


def _rewrite_lines(path: Path, lines: list[str]) -> None:
    """Replace *path* with *lines*, atomically (a crash leaves old or new)."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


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
    """
    for original, processing_path in processing_files:
        if processing_path.exists():
            try:
                if original.exists():
                    # Original was recreated by hook — append our unprocessed
                    # data to the new file.
                    with open(original, "a") as dst, open(processing_path) as src:
                        dst.write(src.read())
                    processing_path.unlink(missing_ok=True)
                else:
                    os.rename(processing_path, original)
            except OSError:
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
