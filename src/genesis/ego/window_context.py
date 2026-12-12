"""Structured history and incremental context for an Ego window."""

import logging
from collections import Counter
from datetime import UTC, datetime, timedelta

from genesis.db.crud import observations
from genesis.ego.context import ContextReceipts, ContextSections
from genesis.ego.integrity import content_hash
from genesis.ego.types import FocusCategory

_HISTORY_LIMIT = 6000
_TIERS = ("last 7 days", "days 8–30", "days 31–90")
_FOCUS_TYPES = frozenset((*FocusCategory, "continuous"))
logger = logging.getLogger(__name__)


async def tiered_history(db, ego_source: str, *, now: datetime) -> str:
    """Get the latest assessment plus structured cycle and proposal counts."""
    now = now.astimezone(UTC)
    cursor = await db.execute(
        """SELECT focus_summary FROM ego_cycles
           WHERE ego_source = ? ORDER BY created_at DESC, id DESC LIMIT 1""",
        (ego_source,),
    )
    latest = await cursor.fetchone()
    cursor = await db.execute(
        """WITH own_cycles AS (
               SELECT c.id, strftime('%Y-%m-%dT%H:%M:%fZ', julianday(o.created_at)) AS created_at,
                      o.focus_type, o.num_proposals
               FROM ego_cycle_outcomes o JOIN ego_cycles c ON c.id = o.cycle_id
               WHERE c.ego_source = ?
                 AND julianday(o.created_at) BETWEEN julianday(?, '-90 days') AND julianday(?)
           ), proposal_counts AS (
               SELECT p.cycle_id, p.status, count(*) AS total
               FROM ego_proposals p JOIN own_cycles c ON c.id = p.cycle_id
               WHERE p.ego_source IS NULL OR p.ego_source = ?
               GROUP BY p.cycle_id, p.status
           )
           SELECT c.id, c.created_at, c.focus_type, c.num_proposals, p.status, p.total
           FROM own_cycles c LEFT JOIN proposal_counts p ON p.cycle_id = c.id
           ORDER BY julianday(c.created_at) DESC, c.id DESC, p.status""",
        (ego_source, now.isoformat(), now.isoformat(), ego_source),
    )
    cycles = {}
    for cycle_id, created_at, focus_type, num_proposals, status, count in await cursor.fetchall():
        counts = cycles.setdefault(cycle_id, (created_at, focus_type, num_proposals, Counter()))[3]
        if status is not None:
            counts[status] += count

    recent = []
    daily: dict[str, Counter] = {}
    weekly: dict[str, Counter] = {}
    for created_at, focus_type, num_proposals, counts in cycles.values():
        timestamp = datetime.fromisoformat(created_at)
        age = now - timestamp
        if age <= timedelta(days=7):
            focus_label = focus_type if focus_type in _FOCUS_TYPES else "unknown"
            recent.append(
                f"- {timestamp:%Y-%m-%d %H:%MZ} · {focus_label} · "
                f"{num_proposals} proposals{_format_counts(counts)}"
            )
        else:
            day = timestamp.date()
            if age <= timedelta(days=30):
                bucket = daily.setdefault(day.isoformat(), Counter())
            else:
                week = day - timedelta(days=day.weekday())
                bucket = weekly.setdefault(week.isoformat(), Counter())
            bucket["cycles"] += 1
            bucket["proposals"] += num_proposals
            bucket.update(counts)

    def aggregate(groups: dict[str, Counter]) -> list[str]:
        lines = []
        for date, counts in sorted(groups.items(), reverse=True):
            statuses = {key: value for key, value in counts.items() if key not in ("cycles", "proposals")}
            lines.append(f"- {date} · {counts['cycles']} cycles · {counts['proposals']} proposals"
                         f"{_format_counts(statuses)}")
        return lines

    heading = "## Structured Ego History"
    assessment = f"Latest assessment: {latest[0]}" if latest and latest[0] else ""
    tiers = [
        f"### {tier}\n" + "\n".join(lines)
        for tier, lines in zip(_TIERS, (recent, aggregate(daily), aggregate(weekly)), strict=True)
        if lines
    ]
    names = [part.partition("\n")[0][4:] for part in tiers]
    dropped = []
    while True:
        note = f"\nOmitted for length: {', '.join(dropped)}." if dropped else ""
        history = "\n".join(part for part in (heading, assessment, *tiers) if part)
        if len(history) + len(note) <= _HISTORY_LIMIT:
            return history + note
        if not tiers:
            suffix = "\nLatest assessment truncated." + note
            return history[:_HISTORY_LIMIT - len(suffix)].rstrip() + suffix
        tiers.pop()
        dropped.append(names.pop())


def _format_counts(counts) -> str:
    return " · " + ", ".join(f"{name}={count}" for name, count in sorted(counts.items())) if counts else ""


def context_delta(
    sections: ContextSections, sent_hashes: dict[str, str], *, full: bool = False,
) -> tuple[ContextSections, dict[str, str]]:
    """Return the new sections and hashes, advancing state only when the caller sends."""
    current = {key: content_hash(text) for key, text in sections if full or key != "signals"}
    if full:
        return sections, {key: value for key, value in current.items() if key != "signals"}
    changed = [
        (key, text) for key, text in sections if key in current and sent_hashes.get(key) != current[key]
    ]
    removed = [key for key in sent_hashes if key not in current]
    unchanged = [key for key in current if current[key] == sent_hashes.get(key)]
    changed.extend((key, f"Section {key} is no longer present.") for key in removed)
    changed.append(("unchanged_sections", "Unchanged sections: " + (", ".join(unchanged) or "none")))
    return changed, current


async def record_context_receipts(db, sections: ContextSections, receipts: ContextReceipts) -> None:
    """Record the observations from sections that were sent to the session."""
    ids = list(dict.fromkeys(row_id for key, _ in sections for row_id in receipts.get(key, ())))
    if ids:
        try:
            await observations.increment_retrieved_batch(db, ids)
        except Exception:
            logger.warning("Failed to record continuous Ego context receipts", exc_info=True)
