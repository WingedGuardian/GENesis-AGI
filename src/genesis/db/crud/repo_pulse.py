"""CRUD for repo_pulse_runs/_annotations — the repo-pulse annotator store.

Session-manager PR-4a: rows record PR ↔ open-ledger-item matches made by the
detached ``scripts/repo_pulse_worker.py`` subprocess (short-lived RW conn,
WAL + busy_timeout). Read by the charter injector (proposals), the dashboard
Sessions tab (PR-4b), and the reconciliation sweep at the start of each run.

Only the EXACT tier (explicit ``Ledger: <id>`` marker) ever touches the live
``session_ledger`` — and that write goes through ``session_charters
.ledger_update``, not here. Everything in this module is annotation-side.

Subprocess writers do NOT run migrations, so writers guard on table existence
(cached per-process, TRUE result only — the capability_shadow pattern) and
no-op pre-migration. Migration 0062 is the sole schema authority; nothing
here creates tables.
"""

from __future__ import annotations

import aiosqlite

RUN_STATUSES = ("ok", "failed", "timeout", "lock_busy", "no_new_prs")
TIERS = ("exact", "fuzzy")
# Which store an annotation's item_id addresses (a8a4f59e). Absent → 'ledger'
# (the original lane), so pre-target_kind callers keep working unchanged.
TARGET_KINDS = ("ledger", "follow_up")
ANNOTATION_STATUSES = ("applied", "proposed", "confirmed", "rejected", "superseded")
# Terminal states a 'proposed' annotation may resolve to (reconciliation / 4b buttons).
RESOLUTION_STATUSES = ("confirmed", "rejected", "superseded")

# Per-process cache: only the TRUE result is cached — a missing table
# (pre-migration window) is re-checked every call so a subprocess writer
# self-heals the moment the server migration lands.
_tables_verified = False


async def _tables_available(db: aiosqlite.Connection) -> bool:
    global _tables_verified
    if _tables_verified:
        return True
    cursor = await db.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN "
        "('repo_pulse_runs', 'repo_pulse_annotations')"
    )
    row = await cursor.fetchone()
    exists = bool(row and row[0] == 2)
    if exists:
        _tables_verified = True
    return exists


_ANNOTATION_INSERT_SQL = (
    "INSERT OR IGNORE INTO repo_pulse_annotations "
    "(id, run_id, observed_at, tier, item_id, item_session_id, "
    "item_text, pr_number, pr_title, pr_merged_at, confidence, "
    "rationale, status, resolved_at, resolution_ref, target_kind) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def _annotation_params(ann: dict, run_id: str) -> tuple:
    """Positional params for ``_ANNOTATION_INSERT_SQL`` from an annotation dict."""
    return (
        ann["id"],
        run_id,
        ann["observed_at"],
        ann["tier"],
        ann["item_id"],
        ann.get("item_session_id"),
        ann.get("item_text"),
        ann["pr_number"],
        ann.get("pr_title"),
        ann.get("pr_merged_at"),
        ann.get("confidence"),
        ann.get("rationale"),
        ann["status"],
        ann.get("resolved_at"),
        ann.get("resolution_ref"),
        ann.get("target_kind", "ledger"),
    )


async def record_run(
    db: aiosqlite.Connection,
    *,
    run_id: str,
    started_at: str,
    finished_at: str | None,
    trigger: str,
    repo: str | None,
    cursor_before: str | None,
    cursor_after: str | None,
    status: str,
    n_prs: int = 0,
    n_open_items: int = 0,
    n_exact: int = 0,
    n_fuzzy: int = 0,
    latency_ms: int | None = None,
    prompt_version: str | None = None,
    model: str | None = None,
    mode: str = "live",
    detail: str | None = None,
    annotations: list[dict] | None = None,
) -> bool:
    """Insert one run row + its annotation rows in a single transaction.

    Returns False (no-op) if the tables don't exist yet (subprocess
    pre-migration window) — the caller must then NOT advance its cursor, so
    the enumeration window is preserved until the migration lands.

    Annotation inserts use INSERT OR IGNORE against the
    ``(tier, item_id, pr_number)`` unique index: a re-covered enumeration
    window re-observing the same match is silently absorbed, never
    duplicated. Annotation dicts carry the _annotations columns minus
    run_id (stamped from the run here); ``id`` and ``observed_at`` are
    per-annotation.
    """
    if status not in RUN_STATUSES:
        raise ValueError(f"invalid run status: {status!r}")
    # Validate EVERYTHING before the first INSERT: a mid-transaction raise
    # would strand an uncommitted run row on the connection (and shared
    # connections are never rolled back here by house rule).
    for ann in annotations or []:
        if ann.get("tier") not in TIERS:
            raise ValueError(f"invalid annotation tier: {ann.get('tier')!r}")
        if ann.get("target_kind", "ledger") not in TARGET_KINDS:
            raise ValueError(f"invalid annotation target_kind: {ann.get('target_kind')!r}")
        if ann.get("status") not in ANNOTATION_STATUSES:
            raise ValueError(f"invalid annotation status: {ann.get('status')!r}")
        if not ann.get("item_id"):
            raise ValueError("annotation missing item_id")
        if not isinstance(ann.get("pr_number"), int):
            raise ValueError(f"annotation pr_number not an int: {ann.get('pr_number')!r}")
    if not await _tables_available(db):
        return False
    await db.execute(
        "INSERT INTO repo_pulse_runs "
        "(run_id, started_at, finished_at, trigger, repo, cursor_before, "
        "cursor_after, status, n_prs, n_open_items, n_exact, n_fuzzy, "
        "latency_ms, prompt_version, model, mode, detail) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            started_at,
            finished_at,
            trigger,
            repo,
            cursor_before,
            cursor_after,
            status,
            n_prs,
            n_open_items,
            n_exact,
            n_fuzzy,
            latency_ms,
            prompt_version,
            model,
            mode,
            detail,
        ),
    )
    for ann in annotations or []:
        await db.execute(_ANNOTATION_INSERT_SQL, _annotation_params(ann, run_id))
    await db.commit()
    return True


async def insert_annotation(
    db: aiosqlite.Connection, ann: dict, *, run_id: str, commit: bool = True
) -> bool:
    """Persist ONE annotation (INSERT OR IGNORE), optionally committing.

    Lets the worker record a follow-up ABSORB and its 'applied' audit annotation
    in a SINGLE transaction: call ``absorb_followup(..., commit=False)`` then this
    with ``commit=True`` on the same connection, so a crash — or a failed
    end-of-run ``record_run`` — can't leave a completed follow_up with no
    annotation. Validates tier/target_kind/status like ``record_run``; a no-op
    returning False before migration 0062 (tables absent)."""
    if ann.get("tier") not in TIERS:
        raise ValueError(f"invalid annotation tier: {ann.get('tier')!r}")
    if ann.get("target_kind", "ledger") not in TARGET_KINDS:
        raise ValueError(f"invalid annotation target_kind: {ann.get('target_kind')!r}")
    if ann.get("status") not in ANNOTATION_STATUSES:
        raise ValueError(f"invalid annotation status: {ann.get('status')!r}")
    if not await _tables_available(db):
        return False
    await db.execute(_ANNOTATION_INSERT_SQL, _annotation_params(ann, run_id))
    if commit:
        await db.commit()
    return True


async def get_annotation(db: aiosqlite.Connection, annotation_id: str) -> dict | None:
    """Single annotation row as a dict, or None (also pre-migration)."""
    if not await _tables_available(db):
        return None
    cursor = await db.execute("SELECT * FROM repo_pulse_annotations WHERE id = ?", (annotation_id,))
    row = await cursor.fetchone()
    return dict(row) if row else None


async def tables_available(db: aiosqlite.Connection) -> bool:
    """Public existence check for callers that must verify storage BEFORE
    taking a side effect elsewhere (the worker gates live-ledger absorbs on
    this — an absorb whose annotation record cannot land would be invisible
    and unguarded on window replay)."""
    return await _tables_available(db)


async def annotation_exists(
    db: aiosqlite.Connection,
    tier: str,
    item_id: str,
    pr_number: int,
    *,
    target_kind: str = "ledger",
) -> bool:
    """True when this (tier, target_kind, item_id, pr_number) match was recorded.

    The worker's re-absorb guard: a re-covered enumeration window (or a
    deliberately reopened item) must not be acted on twice for the same
    PR. Any status counts — a rejected proposal is still a decision made.
    ``target_kind`` scopes by store (ledger vs follow_up ids share the
    uuid4.hex shape); it defaults to 'ledger' so the original lane's
    positional callers are unchanged.
    """
    if tier not in TIERS:
        raise ValueError(f"invalid annotation tier: {tier!r}")
    if target_kind not in TARGET_KINDS:
        raise ValueError(f"invalid target_kind: {target_kind!r}")
    if not await _tables_available(db):
        return False
    cursor = await db.execute(
        "SELECT 1 FROM repo_pulse_annotations "
        "WHERE tier = ? AND target_kind = ? AND item_id = ? AND pr_number = ? LIMIT 1",
        (tier, target_kind, item_id, pr_number),
    )
    return await cursor.fetchone() is not None


async def annotation_by_key(
    db: aiosqlite.Connection,
    tier: str,
    item_id: str,
    pr_number: int,
    *,
    target_kind: str = "ledger",
    pr_merged_at: str | None = None,
) -> dict | None:
    """The single annotation for a (tier, target_kind, item_id, pr_number, pr_merged_at) key.

    At most one row can exist (the dedupe unique index), so this is a point
    lookup, not a scan. The issue-state lane reads the prior row's
    ``pr_merged_at`` (which stores the issue's ``closedAt`` for that lane) to
    tell a replay of the SAME closure event from a distinct later closure.
    Requires ``db.row_factory = aiosqlite.Row``.
    """
    if tier not in TIERS:
        raise ValueError(f"invalid annotation tier: {tier!r}")
    if target_kind not in TARGET_KINDS:
        raise ValueError(f"invalid target_kind: {target_kind!r}")
    if not await _tables_available(db):
        return None
    clauses = ["tier = ?", "target_kind = ?", "item_id = ?", "pr_number = ?"]
    params = [tier, target_kind, item_id, pr_number]
    if pr_merged_at is not None:
        clauses.append("pr_merged_at = ?")
        params.append(pr_merged_at)
    cursor = await db.execute(
        f"SELECT * FROM repo_pulse_annotations WHERE {' AND '.join(clauses)} LIMIT 1",
        tuple(params),
    )
    row = await cursor.fetchone()
    return dict(row) if row else None


async def delete_annotation(db: aiosqlite.Connection, annotation_id: str) -> bool:
    """Physically delete one annotation row (commits). Returns True iff a row changed.

    Exists for ONE caller shape: the issue-state lane superseding an earlier
    observation of the same issue when a DISTINCT closure event arrives. The
    dedupe unique index keys on (tier, target_kind, item_id, issue_number), so
    a resolved ('superseded') prior row would still block the new event's
    annotation forever — the row has to go for the new closure to be recorded.
    The superseded observation's evidence survives on the follow_up itself
    (``resolution_notes``) whenever it ever completed anything.
    """
    if not await _tables_available(db):
        return False
    cursor = await db.execute(
        "DELETE FROM repo_pulse_annotations WHERE id = ?", (annotation_id,)
    )
    await db.commit()
    return bool(cursor.rowcount)


async def resolve_annotation(
    db: aiosqlite.Connection,
    annotation_id: str,
    *,
    status: str,
    resolved_at: str,
    resolution_ref: str | None = None,
) -> bool:
    """Resolve a 'proposed' annotation to a terminal status.

    Only annotations currently in 'proposed' are eligible — applied rows are
    exact-tier facts and terminal rows never flip (so reconciliation and the
    dashboard buttons can't fight). Returns True iff a row changed.
    """
    if status not in RESOLUTION_STATUSES:
        raise ValueError(f"invalid resolution status: {status!r}")
    if not await _tables_available(db):
        return False
    cursor = await db.execute(
        "UPDATE repo_pulse_annotations SET status = ?, resolved_at = ?, "
        "resolution_ref = ? WHERE id = ? AND status = 'proposed'",
        (status, resolved_at, resolution_ref, annotation_id),
    )
    await db.commit()
    return bool(cursor.rowcount)


async def list_runs(db: aiosqlite.Connection, *, limit: int = 200) -> list[dict]:
    """Runs newest first. Assumes a Row factory."""
    lim = max(1, min(int(limit), 1000))
    cursor = await db.execute(
        "SELECT * FROM repo_pulse_runs ORDER BY started_at DESC LIMIT ?", (lim,)
    )
    return [dict(r) for r in await cursor.fetchall()]


async def latest_annotation_per_item(
    db: aiosqlite.Connection,
    item_ids: list[str],
    *,
    status: str,
    target_kind: str,
) -> dict[str, dict]:
    """The NEWEST matching annotation for each of *item_ids*, keyed by item id.

    Exists because :func:`list_annotations` cannot answer this without a row cap,
    and a cap is the wrong shape for a per-row lookup. Filtering that function by
    ``item_ids`` bounds WHICH rows are considered but not HOW MANY results return:
    with one item holding 500 newer annotations, a second item's older one falls
    past the limit and its row comes back undecorated — indistinguishable from a
    row with nothing to report, while the caller still reports the source as read.
    Here the result is at most one row per requested id BY CONSTRUCTION, so there
    is no cap to exceed and no truncation to detect.

    Relies on SQLite's documented bare-column behaviour: in a ``GROUP BY`` query
    using ``MAX()``, the non-aggregated columns come from the row holding that
    maximum. Ties (identical ``observed_at`` within one item) resolve arbitrarily
    but consistently — acceptable, since either row is equally "the newest".
    Requires ``db.row_factory = aiosqlite.Row``.
    """
    if status not in ANNOTATION_STATUSES:
        raise ValueError(f"invalid annotation status: {status!r}")
    if target_kind not in TARGET_KINDS:
        raise ValueError(f"invalid target_kind: {target_kind!r}")
    if not item_ids:
        return {}
    placeholders = ",".join("?" * len(item_ids))
    cursor = await db.execute(
        "SELECT *, MAX(observed_at) AS _newest FROM repo_pulse_annotations "  # noqa: S608
        f"WHERE status = ? AND target_kind = ? AND item_id IN ({placeholders}) "
        "GROUP BY item_id",
        (status, target_kind, *(str(i) for i in item_ids)),
    )
    return {str(r["item_id"]): dict(r) for r in await cursor.fetchall()}


async def list_annotations(
    db: aiosqlite.Connection,
    *,
    session_id: str | None = None,
    status: str | None = None,
    target_kind: str | None = None,
    item_ids: list[str] | None = None,
    limit: int = 500,
) -> list[dict]:
    """Annotations newest first, optionally filtered by session, status,
    target_kind, and/or a specific set of item ids. Each returned dict carries
    ``target_kind`` (SELECT *), so a caller may also dispatch per-row without
    pre-filtering.

    ``item_ids`` exists so a caller decorating a KNOWN set of rows can bound the
    query by that set instead of by ``limit``. Without it such a caller must scan
    the global matching set and trust it fits under the cap — and a result AT the
    cap is a truncated read, indistinguishable from a complete one, so rows past
    the cut silently look like rows with nothing to report. An empty list is a
    real filter (matches nothing), distinct from ``None`` (no filter).
    """
    if status is not None and status not in ANNOTATION_STATUSES:
        raise ValueError(f"invalid annotation status: {status!r}")
    if target_kind is not None and target_kind not in TARGET_KINDS:
        raise ValueError(f"invalid target_kind: {target_kind!r}")
    lim = max(1, min(int(limit), 2000))
    clauses, params = [], []
    if item_ids is not None:
        if not item_ids:
            return []
        placeholders = ",".join("?" * len(item_ids))
        clauses.append(f"item_id IN ({placeholders})")  # noqa: S608 — bound placeholders
        params.extend(str(i) for i in item_ids)
    if session_id is not None:
        clauses.append("item_session_id = ?")
        params.append(session_id)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if target_kind is not None:
        clauses.append("target_kind = ?")
        params.append(target_kind)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    cursor = await db.execute(
        f"SELECT * FROM repo_pulse_annotations {where}"  # noqa: S608 — clauses are literals
        "ORDER BY observed_at DESC LIMIT ?",
        (*params, lim),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def summary(db: aiosqlite.Connection) -> dict:
    """Counts-only health rollup: run status histogram + annotation
    tier/status matrix + fuzzy precision (confirmed / (confirmed+rejected))."""
    out: dict = {"runs": {}, "annotations": {}, "precision": None}
    if not await _tables_available(db):
        return out
    cursor = await db.execute("SELECT status, COUNT(*) AS n FROM repo_pulse_runs GROUP BY status")
    for row in await cursor.fetchall():
        out["runs"][row[0]] = row[1]
    cursor = await db.execute(
        "SELECT tier, status, COUNT(*) AS n FROM repo_pulse_annotations GROUP BY tier, status"
    )
    for row in await cursor.fetchall():
        out["annotations"][f"{row[0]}/{row[1]}"] = row[2]
    confirmed = out["annotations"].get("fuzzy/confirmed", 0)
    rejected = out["annotations"].get("fuzzy/rejected", 0)
    if confirmed + rejected:
        out["precision"] = round(confirmed / (confirmed + rejected), 3)
    return out


async def prune_repo_pulse(
    db: aiosqlite.Connection,
    *,
    older_than_days: int = 45,
    now: str,
) -> int:
    """Delete runs+annotations older than *older_than_days* relative to ISO ``now``.

    Retention for the unbounded pulse store (wired into disk_hygiene.sh),
    mirroring ``prune_session_ledger_shadow``. ``now`` is injected (never
    wall-clock here) so the cutover is deterministic and testable. No-ops
    before migration 0062; never creates tables. Returns rows deleted.
    """
    if not await _tables_available(db):
        return 0
    cutoff = _iso_days_before(now, older_than_days)
    deleted = 0
    cursor = await db.execute("DELETE FROM repo_pulse_annotations WHERE observed_at < ?", (cutoff,))
    deleted += cursor.rowcount or 0
    cursor = await db.execute("DELETE FROM repo_pulse_runs WHERE started_at < ?", (cutoff,))
    deleted += cursor.rowcount or 0
    await db.commit()
    return deleted


def _iso_days_before(now_iso: str, days: int) -> str:
    """Return the ISO8601 timestamp *days* before ``now_iso``."""
    from datetime import datetime, timedelta

    dt = datetime.fromisoformat(now_iso)
    return (dt - timedelta(days=days)).isoformat()
