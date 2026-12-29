"""Pure per-line rules of the session observer (``session_observer.py``).

Which observations are never sent (memory lookups), which waiting lines are
too old to keep, and which tool-class tags a batch's notes carry. No file or
network I/O here: the observer applies these in memory, and its files change
only through its own single backlog write.
"""

from __future__ import annotations

import json
import math
import time

# Observations of these tools are never sent: a memory lookup is not new
# activity, and a note about it would only restate what memory holds (#4287).
MEMORY_TOOL_PREFIX = "mcp__genesis-memory__"

# A note's tool-class tag (spec D7): provenance only, so never searched
# (see genesis.memory.tag_policy).
OBS_TOOL_TAG_PREFIX = "obs_tool:"


def is_memory_lookup(raw: str) -> bool:
    """True for an observation of a Genesis memory tool. A line that is not a
    JSON object is not one: it takes the invalid-line path as before."""
    try:
        obs = json.loads(raw)
    except json.JSONDecodeError:
        return False
    tool = obs.get("tool_name") if isinstance(obs, dict) else None
    return isinstance(tool, str) and tool.startswith(MEMORY_TOOL_PREFIX)


def drop_aged(
    lines: list[str], max_age_s: float | None, now: float | None
) -> tuple[list[str], int]:
    """``lines`` without those stamped more than ``max_age_s`` before ``now``,
    and how many were dropped. A line with no usable timestamp is kept, and so
    is one stamped in the future."""
    if max_age_s is None:
        return lines, 0
    now = time.time() if now is None else now
    # Compare the age, never subtract the limit from a float: a valid limit can
    # be an integer too large for a float, and Python compares those exactly.
    kept = [raw for raw in lines if (ts := obs_ts(raw)) is None or now - ts <= max_age_s]
    return kept, len(lines) - len(kept)


def obs_ts(raw: str) -> float | None:
    """The hook's timestamp on a line, or None when it has no usable one: not a
    JSON object, no ``ts``, or a ``ts`` that is not a finite number (a boolean
    is not one, unlike in the observer's ``_line_ts``, which only orders lines)."""
    try:
        obs = json.loads(raw)
    except json.JSONDecodeError:
        return None
    ts = obs.get("ts") if isinstance(obs, dict) else None
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return None
    try:
        ts = float(ts)
    except OverflowError:  # an integer too large for a float
        return None
    return ts if math.isfinite(ts) else None


def tool_class_tags(observations: list[dict]) -> list[str]:
    """One ``obs_tool:<class>`` tag per tool class in a batch, sorted (spec D7).

    The class is the tool's name; for ``mcp__<server>__<tool>`` it is
    ``<server>``. An observation with no usable tool name adds no tag.
    """
    classes = set()
    for obs in observations:
        tool = obs.get("tool_name")
        if not isinstance(tool, str) or not tool:
            continue
        parts = tool.split("__")
        if parts[0] == "mcp" and len(parts) >= 3 and parts[1]:
            tool = parts[1]
        classes.add(tool)
    return [f"{OBS_TOOL_TAG_PREFIX}{c}" for c in sorted(classes)]
