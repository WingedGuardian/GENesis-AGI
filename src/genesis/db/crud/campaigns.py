"""CRUD operations for campaigns and campaign_runs tables."""

from __future__ import annotations

from typing import Any

from genesis.security.sanitizer import strip_control_chars


async def create_campaign(
    db: Any,
    *,
    id: str,
    name: str,
    strategy_doc_path: str,
    cron_cadence: str,
    created_at: str,
    model: str = "sonnet",
    effort: str = "medium",
    session_profile: str = "campaign",
    status: str = "active",
    state_json: str = "{}",
    pre_checks: str = '["rate_limit", "budget", "slots_available"]',
    max_daily_cost_usd: float = 1.0,
) -> str:
    """Insert a new campaign. Returns the campaign ID."""
    # Hygiene, not validation: the stored name is the single source the job_id
    # (f"campaign_{name}"), log lines, the job_health.job_name column, and the
    # reflection note all derive from — an accidental control char garbles all of
    # them. Strip (never reject) so the stored name is single-line; any printable
    # name is preserved untouched.
    name = strip_control_chars(name)
    if not name:
        # A name made only of control/format characters normalizes to empty. The
        # column is NOT NULL and the scheduler derives its job id from the name,
        # so an empty name would produce an unaddressable campaign. Reject at the
        # storage choke point so no caller can create one.
        raise ValueError("campaign name is empty after control-character removal")
    await db.execute(
        """INSERT INTO campaigns
           (id, name, strategy_doc_path, cron_cadence, model, effort,
            session_profile, status, state_json, pre_checks,
            max_daily_cost_usd, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            id, name, strategy_doc_path, cron_cadence, model, effort,
            session_profile, status, state_json, pre_checks,
            max_daily_cost_usd, created_at,
        ),
    )
    await db.commit()
    return id


async def get_campaign_by_name(db: Any, name: str) -> dict | None:
    """Fetch a campaign by its unique name slug."""
    cursor = await db.execute(
        "SELECT * FROM campaigns WHERE name = ?", (name,)
    )
    row = await cursor.fetchone()
    return dict(row) if row else None


async def get_campaign(db: Any, campaign_id: str) -> dict | None:
    """Fetch a campaign by ID."""
    cursor = await db.execute(
        "SELECT * FROM campaigns WHERE id = ?", (campaign_id,)
    )
    row = await cursor.fetchone()
    return dict(row) if row else None


async def list_campaigns(
    db: Any,
    status_filter: str | None = None,
) -> list[dict]:
    """List campaigns, optionally filtered by status."""
    if status_filter:
        cursor = await db.execute(
            "SELECT * FROM campaigns WHERE status = ? ORDER BY created_at DESC",
            (status_filter,),
        )
    else:
        cursor = await db.execute(
            "SELECT * FROM campaigns ORDER BY created_at DESC"
        )
    return [dict(r) for r in await cursor.fetchall()]


async def list_campaigns_with_pending_runs(db: Any) -> list[dict]:
    """Campaigns that have at least one run still ``outcome='pending'``.

    Drives the pending-session reaper so its cost is proportional to actual
    in-flight/abandoned work rather than the total campaign count — a campaign
    with no pending runs needs neither capture nor orphan reconciliation. A
    dispatched-but-uncaptured session always has a pending run row, so this set
    is exactly the reaper's work set.
    """
    cursor = await db.execute(
        "SELECT DISTINCT c.* FROM campaigns c "
        "JOIN campaign_runs r ON r.campaign_id = c.id "
        "WHERE r.outcome = 'pending'"
    )
    return [dict(r) for r in await cursor.fetchall()]


async def update_campaign(db: Any, campaign_id: str, **fields: Any) -> None:
    """Update arbitrary fields on a campaign row."""
    if not fields:
        return
    # Same hygiene as create_campaign: a rename must not smuggle a control char
    # into the stored name (see create_campaign).
    if "name" in fields and isinstance(fields["name"], str):
        fields["name"] = strip_control_chars(fields["name"])
        if not fields["name"]:
            raise ValueError("campaign name is empty after control-character removal")
    set_clause = ", ".join(f"{k} = ?" for k in fields)
    values = list(fields.values()) + [campaign_id]
    await db.execute(
        f"UPDATE campaigns SET {set_clause} WHERE id = ?",  # noqa: S608
        values,
    )
    await db.commit()


async def update_campaign_state(
    db: Any, campaign_id: str, state_json: str
) -> None:
    """Update the campaign's state JSON blob."""
    await db.execute(
        "UPDATE campaigns SET state_json = ? WHERE id = ?",
        (state_json, campaign_id),
    )
    await db.commit()


async def create_run(
    db: Any,
    *,
    id: str,
    campaign_id: str,
    started_at: str,
    trigger_type: str = "scheduled",
    state_snapshot: str | None = None,
) -> str:
    """Insert a new campaign run. Returns the run ID."""
    await db.execute(
        """INSERT INTO campaign_runs
           (id, campaign_id, started_at, trigger_type, state_snapshot)
           VALUES (?, ?, ?, ?, ?)""",
        (id, campaign_id, started_at, trigger_type, state_snapshot),
    )
    await db.commit()
    return id


async def complete_run(
    db: Any,
    run_id: str,
    *,
    outcome: str,
    summary: str | None = None,
    skip_reason: str | None = None,
    cost_usd: float = 0.0,
    session_id: str | None = None,
    finished_at: str | None = None,
    only_if_pending: bool = False,
) -> int:
    """Mark a run as completed with outcome details.

    When ``only_if_pending`` is True the UPDATE is gated on the row still
    being ``outcome='pending'`` — used as an optimistic lock so two concurrent
    capture paths (the cron tick and the pending-session reaper) cannot both
    "win" and double-process the same run. Returns the number of rows changed
    (1 if this caller claimed the run, 0 if it was already completed).
    """
    sql = (
        "UPDATE campaign_runs "
        "SET outcome = ?, summary = ?, skip_reason = ?, cost_usd = ?, "
        "    session_id = ?, finished_at = ? "
        "WHERE id = ?"
    )
    params: list[Any] = [
        outcome, summary, skip_reason, cost_usd, session_id, finished_at, run_id,
    ]
    if only_if_pending:
        sql += " AND outcome = 'pending'"
    cursor = await db.execute(sql, params)
    await db.commit()
    return cursor.rowcount


async def increment_campaign_totals(
    db: Any, campaign_id: str, cost_usd: float
) -> None:
    """Atomically bump a campaign's run/cost counters.

    Uses a SQL-level increment (``total_runs = total_runs + 1``) rather than a
    read-modify-write so concurrent capture paths cannot clobber each other's
    update and lose a count.
    """
    await db.execute(
        "UPDATE campaigns "
        "SET total_runs = total_runs + 1, total_cost_usd = total_cost_usd + ? "
        "WHERE id = ?",
        (cost_usd, campaign_id),
    )
    await db.commit()


async def get_run(db: Any, run_id: str) -> dict | None:
    """Fetch a single campaign run by ID."""
    cursor = await db.execute(
        "SELECT * FROM campaign_runs WHERE id = ?", (run_id,)
    )
    row = await cursor.fetchone()
    return dict(row) if row else None


async def mark_orphan_runs_superseded(
    db: Any,
    campaign_id: str,
    keep_run_id: str | None,
    older_than: str,
    finished_at: str,
) -> int:
    """Resolve abandoned pending runs left by a crash/double-dispatch.

    A run is orphaned when it is still ``outcome='pending'`` but is no longer
    the campaign's active pending run (``id != keep_run_id``) — its dispatch
    was superseded without ever being captured. Marks such rows
    ``outcome='error', skip_reason='superseded'`` so attempt/run accounting
    reconciles. ``keep_run_id`` of None resolves all (other) pending rows.

    ``older_than`` (ISO timestamp) is a grace guard: only rows whose
    ``started_at < older_than`` are eligible. This protects a run that is in
    the middle of being dispatched (created, but its state pointer not yet
    written) from being mistaken for an orphan. Returns rows reconciled.
    """
    sql = (
        "UPDATE campaign_runs "
        "SET outcome = 'error', skip_reason = 'superseded', finished_at = ? "
        "WHERE campaign_id = ? AND outcome = 'pending' AND started_at < ?"
    )
    params: list[Any] = [finished_at, campaign_id, older_than]
    if keep_run_id is not None:
        sql += " AND id != ?"
        params.append(keep_run_id)
    cursor = await db.execute(sql, params)
    await db.commit()
    return cursor.rowcount


async def list_runs(
    db: Any,
    campaign_id: str,
    limit: int = 10,
) -> list[dict]:
    """List recent runs for a campaign, newest first."""
    cursor = await db.execute(
        """SELECT * FROM campaign_runs
           WHERE campaign_id = ?
           ORDER BY started_at DESC
           LIMIT ?""",
        (campaign_id, limit),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def count_runs_by_outcome(db: Any, campaign_id: str) -> dict[str, int]:
    """Return run counts grouped by outcome (pending/success/skip/error).

    Lets the dashboard show honest "completed vs attempts" numbers rather than
    conflating dispatched-but-uncaptured runs with completed ones.
    """
    cursor = await db.execute(
        "SELECT outcome, COUNT(*) AS n FROM campaign_runs "
        "WHERE campaign_id = ? GROUP BY outcome",
        (campaign_id,),
    )
    return {row["outcome"]: int(row["n"]) for row in await cursor.fetchall()}


async def count_runs_by_outcome_all(db: Any) -> dict[str, dict[str, int]]:
    """Run-outcome counts for ALL campaigns in one grouped query.

    Returns {campaign_id: {outcome: n}}. Lets the dashboard list endpoint avoid
    an N-queries-per-campaign loop.
    """
    cursor = await db.execute(
        "SELECT campaign_id, outcome, COUNT(*) AS n FROM campaign_runs "
        "GROUP BY campaign_id, outcome"
    )
    out: dict[str, dict[str, int]] = {}
    for row in await cursor.fetchall():
        out.setdefault(row["campaign_id"], {})[row["outcome"]] = int(row["n"])
    return out


async def get_daily_cost_all(db: Any, date_str: str) -> dict[str, float]:
    """Per-campaign cost for a given UTC day in one grouped query.

    Returns {campaign_id: cost_usd} (only campaigns with runs that day).
    """
    cursor = await db.execute(
        "SELECT campaign_id, COALESCE(SUM(cost_usd), 0.0) AS total "
        "FROM campaign_runs WHERE started_at LIKE ? || '%' "
        "GROUP BY campaign_id",
        (date_str,),
    )
    return {row["campaign_id"]: float(row["total"]) for row in await cursor.fetchall()}


async def get_latest_runs_all(db: Any) -> dict[str, dict[str, Any]]:
    """Return the latest campaign_runs row per campaign_id in a single query.

    Returns {campaign_id: {"started_at": ..., "finished_at": ..., "outcome": ...,
    "skip_reason": ...}}. Lets the dashboard list endpoint show the latest tick
    and outcome (including skips) without an N+1 query per campaign.
    """
    cursor = await db.execute(
        """SELECT campaign_id, started_at, finished_at, outcome, skip_reason
           FROM (
               SELECT campaign_id, started_at, finished_at, outcome, skip_reason,
                      ROW_NUMBER() OVER (
                          PARTITION BY campaign_id
                          ORDER BY started_at DESC, rowid DESC
                      ) AS rn
               FROM campaign_runs
           )
           WHERE rn = 1"""
    )
    return {
        row["campaign_id"]: {
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "outcome": row["outcome"],
            "skip_reason": row["skip_reason"],
        }
        for row in await cursor.fetchall()
    }


async def get_daily_cost(
    db: Any,
    campaign_id: str,
    date_str: str,
) -> float:
    """Sum cost_usd for runs on a given date (YYYY-MM-DD prefix match)."""
    cursor = await db.execute(
        """SELECT COALESCE(SUM(cost_usd), 0.0) AS total
           FROM campaign_runs
           WHERE campaign_id = ?
             AND started_at LIKE ? || '%'""",
        (campaign_id, date_str),
    )
    row = await cursor.fetchone()
    return float(row["total"]) if row else 0.0
