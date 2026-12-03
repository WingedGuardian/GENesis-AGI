"""Tell the owner when the steering rules near the room their session part has (#2862).

The session-start hook carries STEERING in a part with a fixed budget, and past
that room sessions no longer see every rule. The awareness loop calls
``check_steering_size`` on its hourly tick: it reads the resolved STEERING (the
shipped file plus the install's local layer) and raises an
``infrastructure_alert`` once the text passes 80% of the room, then again at
each further 1,000 characters, resolving it when the text shrinks back below
80%. A level check rather than a check at each write, so every way steering
grows is covered: captured rules, dashboard saves, hand edits, a deploy that
grows the shipped file, and an install already past a step when this ships.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

SOURCE = "steering_size_monitor"
_TYPE = "infrastructure_alert"
_NAME = "STEERING.md"
#: What the hook's steering part leaves for STEERING's text, in the UTF-16 units
#: its budget is billed in: the 9,800-unit part less its recovery header and
#: audit-line reserve. Those carry install paths, so the real room moves by a
#: few dozen units per install; a test pins this against the real hook.
STEERING_ROOM = 9_300
FIRST_STEP = STEERING_ROOM * 4 // 5
STEP = 1_000
# infrastructure_alert rows expire after 3 days and the dedup sees only open
# rows, so an alert would otherwise come back every 3 days. Each stays open
# until this check resolves it: one alert per step.
_OPEN_UNTIL_RESOLVED = timedelta(days=3650)


@dataclass(frozen=True)
class Alert:
    step: int  # the highest step the text has passed: dedup and resolve key
    priority: str
    message: str


def size(text: str | None) -> int:
    """*text*'s length in UTF-16 code units, the unit the hook's budget is billed in."""
    return len((text or "").encode("utf-16-le")) // 2


def step_for(n: int) -> int | None:
    """The highest step at or below *n*, or None below the first.

    The steps are 80% of the room and every 1,000 above it while under the room,
    then the room itself and every 1,000 above that: reaching the room is a
    step of its own, so it is never hidden inside the step before it.
    """
    if n < FIRST_STEP:
        return None
    if n < STEERING_ROOM:
        return FIRST_STEP + (n - FIRST_STEP) // STEP * STEP
    return STEERING_ROOM + (n - STEERING_ROOM) // STEP * STEP


def _steps_through(n: int) -> list[int]:
    """Every step at or below *n*, lowest first."""
    return [*range(FIRST_STEP, STEERING_ROOM, STEP), *range(STEERING_ROOM, n + 1, STEP)]


def assess(text: str | None, local: Path) -> Alert | None:
    """The alert the resolved STEERING *text* calls for, or None. Pure: no I/O.

    The message fits the 200 characters both delivery surfaces keep, path first.
    """
    n = size(text)
    step = step_for(n)
    if step is None:
        return None
    over = n >= STEERING_ROOM
    return Alert(
        step,
        # At the room, sessions are already missing rules: the fast path.
        "critical" if over else "high",
        f"Steering is {n * 100 // STEERING_ROOM}% of its session room; trim {local}. "
        + ("Sessions now miss some rules" if over else "Past 100%, sessions miss some rules")
        + " (the file keeps them all).",
    )


def _hash(step: int) -> str:
    return hashlib.sha256(f"steering_size:{step}".encode()).hexdigest()


async def check_steering_size(db, identity_dir: Path | None = None) -> None:
    """Raise, move or resolve the steering size alert. Never raises into the tick."""
    if db is None:
        return
    try:
        from genesis.db.crud import observations
        from genesis.identity.paths import local_path, read_identity

        identity_dir = identity_dir or Path(__file__).parent
        now = datetime.now(UTC)
        try:
            text = read_identity(_NAME, identity_dir)
        except (OSError, UnicodeDecodeError, ValueError):
            # Unreadable says nothing about its size: neither alert nor resolve.
            # The session-start hook reports an unreadable identity file itself.
            logger.warning("steering size check could not read %s", _NAME, exc_info=True)
            return
        alert = assess(text, local_path(_NAME, identity_dir))
        if alert is None:
            await observations.resolve_by_source_and_type(
                db,
                source=SOURCE,
                type=_TYPE,
                resolved_at=now.isoformat(),
                resolution_notes="auto-resolved: steering is back under 80% of its room",
            )
            return
        # One open alert, at the highest step passed. The new row first, then the
        # old one retired: a failure between the two never leaves none open, which
        # would announce an unchanged step again.
        # The predecessor is the newest open row: the same row carry_surfacing
        # copies from, so the step compared and the history carried agree even
        # when a failed supersede left two rows open.
        cursor = await db.execute(
            "SELECT content_hash, priority FROM observations WHERE source = ? AND type = ? "
            "AND resolved = 0 ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (SOURCE, _TYPE),
        )
        newest = await cursor.fetchone()
        steps = {_hash(s): s for s in _steps_through(max(size(text), STEERING_ROOM) + 100 * STEP)}
        before = steps.get(newest[0]) if newest else None
        new_id = str(uuid.uuid4())
        created = await observations.create(
            db,
            id=new_id,
            source=SOURCE,
            type=_TYPE,
            content=alert.message,
            priority=alert.priority,
            created_at=now.isoformat(),
            expires_at=(now + _OPEN_UNTIL_RESOLVED).isoformat(),
            content_hash=_hash(alert.step),
            skip_if_duplicate=True,
        )
        if created and before is not None and alert.step < before:
            # A shrink to a lower step is not news: the owner already saw more.
            # A critical row still pages unless the row it replaces was critical.
            await observations.carry_surfacing(
                db,
                source=SOURCE,
                type=_TYPE,
                to_id=new_id,
                carry_surfaced_at=alert.priority != "critical" or newest[1] == "critical",
            )
        await observations.supersede_except_hash(
            db,
            source=SOURCE,
            type=_TYPE,
            keep_content_hash=_hash(alert.step),
            resolved_at=now.isoformat(),
            resolution_notes="superseded: steering is at a different size step",
        )
    except Exception:
        # WARNING, not debug: a crash here reads as "nothing to report" everywhere.
        logger.warning("steering size check failed", exc_info=True)
