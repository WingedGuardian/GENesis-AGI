"""Schema migrations, table creation, and seed data insertion."""

from __future__ import annotations

import contextlib
import logging

import aiosqlite

from genesis.db.schema._tables import (
    BUDGET_SEED,
    DEPTH_THRESHOLDS_SEED,
    DRIVE_WEIGHTS_SEED,
    FTS5_DDL,
    INDEXES,
    KNOWLEDGE_FTS5_DDL,
    SIGNAL_WEIGHTS_SEED,
    TABLES,
)

logger = logging.getLogger(__name__)


async def create_all_tables(db: aiosqlite.Connection) -> None:
    """Create all Genesis tables and indexes."""
    for ddl in TABLES.values():
        await db.execute(ddl)

    # FTS5 — skip if not available (e.g., some in-memory test builds)
    with contextlib.suppress(Exception):
        await db.execute(FTS5_DDL)
    with contextlib.suppress(Exception):
        await db.execute(KNOWLEDGE_FTS5_DDL)

    # Schema migrations BEFORE indexes — migrations add columns that indexes may reference
    await _migrate_add_columns(db)

    from genesis.db.relay_voice_schema import add_relay_voice_columns

    await add_relay_voice_columns(db)

    from genesis.db.ego_windows_schema import install_ego_window_schema

    await install_ego_window_schema(db)

    from genesis.db.ego_cycle_search_schema import install_ego_cycle_search_schema

    await install_ego_cycle_search_schema(db)

    from genesis.db.peer_status import install_base

    await install_base(db)

    # INVARIANT: every column an entry below references must already exist here —
    # i.e. it is in a canonical CREATE TABLE above OR added by
    # _migrate_add_columns. A legacy DB only has the numbered-migration runner
    # AFTER this point (runtime/init/db.py), so indexing a column that only a
    # numbered migration adds crashes bootstrap before that migration runs (the
    # #1123/#1127 class). tests/test_db/test_schema_base_path_parity.py guards it.

    for idx in INDEXES:
        await db.execute(idx)


async def _try_alter(db: aiosqlite.Connection, sql: str, label: str) -> None:
    """Run an ALTER TABLE idempotently — suppress 'duplicate column', log real errors."""
    try:
        await db.execute(sql)
    except Exception as exc:
        msg = str(exc).lower()
        if "duplicate column" not in msg and "already exists" not in msg:
            logger.error("Migration %s failed: %s", label, exc, exc_info=True)


async def _intersection_copy(
    db: aiosqlite.Connection,
    *,
    src: str,
    dst: str,
    or_ignore: bool = False,
) -> None:
    """Copy rows ``src`` -> ``dst`` over the intersection of their columns, by NAME.

    Used by table-rebuild migrations (SQLite can't ALTER a CHECK/UNIQUE, so the
    table is rebuilt as ``dst`` then renamed over ``src``). Computing the copy
    column list at runtime from ``PRAGMA table_info`` — instead of a hardcoded
    list frozen at some past column set — means a rebuild can never silently
    DROP a column's data: whatever the live table actually has, if ``dst`` also
    declares it, it is copied; columns only ``dst`` has take their DEFAULT.

    Drift guard: if the LIVE table has any column ``dst`` does NOT (a rebuild
    target that has fallen behind the canonical DDL), this RAISES rather than
    dropping that column's data. Both callers wrap the rebuild in a fail-soft
    try/except that leaves the ORIGINAL table intact and logs — so genuine drift
    (a dev error that escaped the base-vs-rebuild parity test) fails the CHECK/
    UNIQUE upgrade for that one boot but never loses data, and self-heals once
    the rebuild CREATE is corrected. Dropping-then-logging would be the "mute the
    symptom" antipattern; preserving irreversible data and failing loud is the
    right default.

    ``or_ignore`` copies with INSERT OR IGNORE (rebuilds that add a UNIQUE
    constraint dedup on it — first row per key wins); the number of rows dropped
    by that dedup is logged so the row-level loss the column drift-guard cannot
    see is still surfaced.

    Table/column names are schema identifiers (from PRAGMA or in-repo string
    literals), never user input, so the f-string interpolation is safe.
    """
    cur = await db.execute(f"PRAGMA table_info({src})")  # noqa: S608
    src_cols = [r[1] for r in await cur.fetchall()]
    cur = await db.execute(f"PRAGMA table_info({dst})")  # noqa: S608
    dst_cols = {r[1] for r in await cur.fetchall()}

    dropped = [c for c in src_cols if c not in dst_cols]
    if dropped:
        # Refuse to proceed: copying only the shared columns would permanently
        # drop `dropped`'s data. Raise so the caller's fail-soft handler keeps
        # the original table (recoverable) instead of losing data (irreversible).
        raise RuntimeError(
            f"Table-rebuild drift: column(s) {dropped} exist on live '{src}' but "
            f"not on rebuild target '{dst}'; refusing to copy and drop their "
            f"data. Add them to the '{dst}' CREATE in _migrations.py to match the "
            f"canonical _tables.py DDL."
        )

    shared = [c for c in src_cols if c in dst_cols]
    collist = ", ".join(shared)
    verb = "INSERT OR IGNORE INTO" if or_ignore else "INSERT INTO"
    await db.execute(f"{verb} {dst} ({collist}) SELECT {collist} FROM {src}")  # noqa: S608

    if or_ignore:
        # dst was freshly created empty before this copy, so its row count is the
        # number actually inserted; the shortfall vs src is what OR IGNORE dropped.
        cur = await db.execute(f"SELECT COUNT(*) FROM {src}")  # noqa: S608
        src_count = (await cur.fetchone())[0]
        cur = await db.execute(f"SELECT COUNT(*) FROM {dst}")  # noqa: S608
        dst_count = (await cur.fetchone())[0]
        merged = src_count - dst_count
        if merged > 0:
            logger.info(
                "Table-rebuild dedup: %s row(s) in '%s' collided on the new "
                "UNIQUE constraint and were dropped (first row per key wins).",
                merged, src,
            )


async def _capture_entity_aux(db: aiosqlite.Connection) -> list[str]:
    """CREATE-SQL of local secondary indexes+triggers on ``entities`` that a
    table rebuild's ``DROP TABLE`` auto-removes and must replay. Excludes
    ``idx_entities_norm`` (recreated explicitly) and auto-indexes (``sql IS
    NULL``, recreated by the new UNIQUE). Mirrors the self-contained copy in
    migration 0083."""
    cursor = await db.execute(
        "SELECT sql FROM sqlite_master "
        "WHERE tbl_name='entities' AND type IN ('index','trigger') "
        "AND sql IS NOT NULL AND name != 'idx_entities_norm'"
    )
    return [r[0] for r in await cursor.fetchall()]


async def _replay_entity_aux(db: aiosqlite.Connection, captured: list[str]) -> None:
    """Recreate captured aux objects after the RENAME. A replay failure raises
    inside the caller's savepoint → the whole rebuild rolls back loud rather
    than silently losing the object."""
    for sql in captured:
        await db.execute(sql)


async def _migrate_add_columns(db: aiosqlite.Connection) -> None:
    """Idempotent ALTER TABLE migrations for columns added after Phase 0."""

    # Phase 7: quarantined flag on procedural_memory
    await _try_alter(db,
        "ALTER TABLE procedural_memory ADD COLUMN quarantined INTEGER NOT NULL DEFAULT 0",
        "procedural_memory.quarantined")

    # Phase 8: delivery_id on outreach_history
    await _try_alter(db,
        "ALTER TABLE outreach_history ADD COLUMN delivery_id TEXT",
        "outreach_history.delivery_id")

    # Dedup enhancement: content_hash on outreach_history
    await _try_alter(db,
        "ALTER TABLE outreach_history ADD COLUMN content_hash TEXT",
        "outreach_history.content_hash")

    # Inbox audit: retry_count on inbox_items
    await _try_alter(db,
        "ALTER TABLE inbox_items ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0",
        "inbox_items.retry_count")

    # Inbox audit: evaluated_content on inbox_items (for delta-only re-evaluation)
    await _try_alter(db,
        "ALTER TABLE inbox_items ADD COLUMN evaluated_content TEXT",
        "inbox_items.evaluated_content")

    # Inbox URL-level batching: drop_id groups the eval-batches carved from one
    # file's delta; batch_items stores that batch's exact logical items (new
    # writes use the versioned JSON-in-TEXT codec in inbox_items CRUD) so resume
    # re-dispatches the delta (not a full-file re-read) and survives restart.
    await _try_alter(db,
        "ALTER TABLE inbox_items ADD COLUMN drop_id TEXT",
        "inbox_items.drop_id")
    await _try_alter(db,
        "ALTER TABLE inbox_items ADD COLUMN batch_items TEXT",
        "inbox_items.batch_items")

    # Follow-up dedup: idempotent re-evaluation guard. dedup_key = hash of
    # (source, normalized url/title, next_step) so re-evaluating the same URL
    # does not pile duplicate follow-up rows.
    await _try_alter(db,
        "ALTER TABLE follow_ups ADD COLUMN dedup_key TEXT",
        "follow_ups.dedup_key")

    # a8a4f59e: which store a repo-pulse annotation's item_id addresses
    # ('ledger' | 'follow_up').
    await _try_alter(db,
        "ALTER TABLE repo_pulse_annotations ADD COLUMN target_kind TEXT NOT NULL DEFAULT 'ledger'",
        "repo_pulse_annotations.target_kind")
    # ...and widen its dedupe index HERE too, not only in migration 0084: the
    # INDEXES pass below uses CREATE ... IF NOT EXISTS, which cannot replace an
    # already-existing 3-col idx_rpa_dedupe. Without this, a legacy DB upgraded
    # via create_all_tables (whichever runs first vs the numbered runner) keeps
    # the 3-col UNIQUE and INSERT OR IGNORE silently drops one store's annotation
    # for a shared (tier,item_id,pr). Safe: a pre-0084 DB has no follow_up-target
    # rows yet, so the narrower->wider swap can't collide. Best-effort (0084 is
    # the authoritative swap); runs after the column ALTER so the 4-col ref is valid.
    with contextlib.suppress(Exception):
        await db.execute("DROP INDEX IF EXISTS idx_rpa_dedupe")
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_rpa_dedupe "
            "ON repo_pulse_annotations(tier, target_kind, item_id, pr_number)"
        )

    # B2b dispatch follow-through: who created an intention — 'ego' (LLM,
    # counts against MAX_ACTIVE_PER_SOURCE) or 'system' (mechanical dispatch
    # follow-through, bypasses the cap). Mirrored in migration 0086.
    await _try_alter(db,
        "ALTER TABLE ego_intentions ADD COLUMN origin TEXT NOT NULL DEFAULT 'ego'",
        "ego_intentions.origin")

    # Phase 9: thread_id on cc_sessions (for forum topic multi-session)
    await _try_alter(db,
        "ALTER TABLE cc_sessions ADD COLUMN thread_id TEXT",
        "cc_sessions.thread_id")
    # Origin chat id (2026-07-22): the real Telegram chat.id at intake, so a
    # background RESULT delivery reaches the exact origin (DM, group, or forum
    # topic) instead of assuming every no-thread origin is a DM.
    await _try_alter(
        db,
        "ALTER TABLE cc_sessions ADD COLUMN chat_id TEXT",
        "cc_sessions.chat_id")

    # Phase 9: rate limit tracking on cc_sessions
    await _try_alter(db,
        "ALTER TABLE cc_sessions ADD COLUMN rate_limited_at TEXT",
        "cc_sessions.rate_limited_at")
    await _try_alter(db,
        "ALTER TABLE cc_sessions ADD COLUMN rate_limit_resumes_at TEXT",
        "cc_sessions.rate_limit_resumes_at")

    # Post-Phase-9: content_hash for observation dedup
    await _try_alter(db,
        "ALTER TABLE observations ADD COLUMN content_hash TEXT",
        "observations.content_hash")

    # Observation surfacing: track when observations are delivered to user
    await _try_alter(db,
        "ALTER TABLE observations ADD COLUMN surfaced_at TEXT",
        "observations.surfaced_at")

    # Procedure activation: tier + tool trigger for layered procedure surfacing
    await _try_alter(db,
        "ALTER TABLE procedural_memory ADD COLUMN activation_tier TEXT NOT NULL DEFAULT 'DORMANT'",
        "procedural_memory.activation_tier")
    await _try_alter(db,
        "ALTER TABLE procedural_memory ADD COLUMN tool_trigger TEXT",
        "procedural_memory.tool_trigger")

    # Reflection starvation fix: add micro_count_since_light signal weight
    await db.execute(
        "INSERT OR IGNORE INTO signal_weights "
        "(signal_name, source_mcp, current_weight, initial_weight, min_weight, max_weight, feeds_depths) "
        "VALUES ('micro_count_since_light', 'awareness_loop', 0.5, 0.5, 0.0, 1.0, '[\"Light\"]')"
    )

    # 2026-04-11: remove unprocessed_memory_backlog signal weight.
    # The retrieval-coverage metric was being misinterpreted by the Deep
    # depth scorer as reflection urgency — a high value meant "many obs
    # never retrieved," which is a retrieval pipeline health issue, not a
    # cue to schedule Deep reflections. Signal collectors, cognitive-state
    # flag, and this weight row all removed in the same sweep.
    await db.execute(
        "DELETE FROM signal_weights WHERE signal_name = 'unprocessed_memory_backlog'"
    )

    # Cognitive state catch-22: stale_pending_items signal was collected
    # but had no weight row, contributing zero to Deep scorer.
    await db.execute(
        "INSERT OR IGNORE INTO signal_weights "
        "(signal_name, source_mcp, current_weight, initial_weight, "
        "min_weight, max_weight, feeds_depths) "
        "VALUES ('stale_pending_items', 'genesis', 0.45, 0.45, 0.0, 1.0, "
        "'[\"Deep\"]')"
    )

    # Reflection starvation fix: tighten strategic ceiling from 7d to 3d
    # Only apply if still at default 604800 to avoid overwriting manual tuning
    await db.execute(
        "UPDATE depth_thresholds SET ceiling_window_seconds = 259200 "
        "WHERE depth_name = 'Strategic' AND ceiling_window_seconds = 604800"
    )

    # Threshold retuning 2026-03-21: lower conservative defaults that produced
    # only ~12 reflections across 6800 ticks.  Guard conditions prevent
    # overwriting manually tuned values.
    await db.execute(
        "UPDATE depth_thresholds SET threshold = 0.30 "
        "WHERE depth_name = 'Micro' AND threshold = 0.50"
    )
    await db.execute(
        "UPDATE depth_thresholds SET threshold = 0.60 "
        "WHERE depth_name = 'Light' AND threshold = 0.80"
    )
    await db.execute(
        "UPDATE depth_thresholds SET threshold = 0.45 "
        "WHERE depth_name = 'Deep' AND threshold = 0.55"
    )

    # Dashboard Phase 4: CC shadow cost tracking on cc_sessions
    await _try_alter(db,
        "ALTER TABLE cc_sessions ADD COLUMN cost_usd REAL DEFAULT 0.0",
        "cc_sessions.cost_usd")
    await _try_alter(db,
        "ALTER TABLE cc_sessions ADD COLUMN input_tokens INTEGER DEFAULT 0",
        "cc_sessions.input_tokens")
    await _try_alter(db,
        "ALTER TABLE cc_sessions ADD COLUMN output_tokens INTEGER DEFAULT 0",
        "cc_sessions.output_tokens")

    # Dashboard Phase 4: call site last run tracking
    # CREATE TABLE IF NOT EXISTS is inherently idempotent — no suppress needed
    await db.execute("""
        CREATE TABLE IF NOT EXISTS call_site_last_run (
            call_site_id TEXT PRIMARY KEY,
            last_run_at TEXT NOT NULL,
            provider_used TEXT,
            model_id TEXT,
            response_text TEXT,
            input_tokens INTEGER,
            output_tokens INTEGER,
            success INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL
        )
    """)

    # Dashboard Phase 5: backfill call_site_last_run from cost_events history
    # Uses a correlated subquery to select columns from the actual most-recent row
    # per call site (not arbitrary values from GROUP BY).
    try:
        await db.execute("""
            INSERT OR IGNORE INTO call_site_last_run
                (call_site_id, last_run_at, provider_used, model_id,
                 response_text, input_tokens, output_tokens, success, updated_at)
            SELECT
                json_extract(ce.metadata, '$.call_site'),
                ce.created_at,
                ce.provider,
                ce.model,
                NULL,
                ce.input_tokens,
                ce.output_tokens,
                1,
                ce.created_at
            FROM cost_events ce
            WHERE json_extract(ce.metadata, '$.call_site') IS NOT NULL
              AND ce.created_at = (
                  SELECT MAX(ce2.created_at)
                  FROM cost_events ce2
                  WHERE json_extract(ce2.metadata, '$.call_site') = json_extract(ce.metadata, '$.call_site')
              )
        """)
    except Exception:
        logger.warning("Backfill of call_site_last_run from cost_events skipped", exc_info=True)

    # Job health persistence — survives restarts (was in-memory only before)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS job_health (
            job_name         TEXT PRIMARY KEY,
            last_run         TEXT,
            last_success     TEXT,
            last_failure     TEXT,
            last_error       TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            total_runs       INTEGER NOT NULL DEFAULT 0,
            total_successes  INTEGER NOT NULL DEFAULT 0,
            total_failures   INTEGER NOT NULL DEFAULT 0,
            updated_at       TEXT NOT NULL,
            -- Exception class name when an exception caused the failure, else
            -- NULL (a semantic failure — e.g. an external quota block). Cleared
            -- on recovery alongside last_error.
            --
            -- LAST on purpose: ALTER TABLE ADD COLUMN appends, so declaring it
            -- last here keeps a fresh install's column ORDER identical to an
            -- upgraded one. Both dashboard readers use SELECT * with dict(row)
            -- (name-based) today, but a positional reader would otherwise
            -- silently disagree between fresh and migrated installs.
            error_type       TEXT
        )
    """)

    # Failure-emitter payloads: error_type on job_health for DBs created before
    # the column existed (the CREATE above only applies to fresh installs).
    await _try_alter(db,
        "ALTER TABLE job_health ADD COLUMN error_type TEXT",
        "job_health.error_type")

    # Dashboard Phase 4: manual error resolution tracking
    # CREATE TABLE IF NOT EXISTS is inherently idempotent — no suppress needed
    await db.execute("""
        CREATE TABLE IF NOT EXISTS resolved_errors (
            id TEXT PRIMARY KEY,
            error_group_key TEXT NOT NULL UNIQUE,
            resolved_by TEXT NOT NULL DEFAULT 'user',
            resolved_at TEXT NOT NULL,
            notes TEXT
        )
    """)

    # Telegram V2 deferred: add direction column + rebuild table to replace
    # the old UNIQUE(chat_id, message_id) with UNIQUE(chat_id, message_id, direction).
    # SQLite cannot ALTER constraints, so we must rebuild the table.
    try:
        # Check if migration is needed (direction column doesn't exist yet)
        cursor = await db.execute("PRAGMA table_info(telegram_messages)")
        columns = {row[1] for row in await cursor.fetchall()}
        if "direction" not in columns:
            await db.execute("""
                CREATE TABLE telegram_messages_new (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id          INTEGER NOT NULL,
                    message_id       INTEGER NOT NULL,
                    thread_id        INTEGER,
                    sender           TEXT NOT NULL,
                    content          TEXT NOT NULL,
                    timestamp        TEXT NOT NULL,
                    reply_to_message_id INTEGER,
                    direction        TEXT NOT NULL DEFAULT 'inbound',
                    UNIQUE(chat_id, message_id, direction)
                )
            """)
            # Copy existing data, flipping negative IDs to positive + outbound
            await db.execute("""
                INSERT OR IGNORE INTO telegram_messages_new
                    (id, chat_id, message_id, thread_id, sender, content,
                     timestamp, reply_to_message_id, direction)
                SELECT id, chat_id,
                       CASE WHEN message_id < 0 THEN -message_id ELSE message_id END,
                       thread_id, sender, content, timestamp, reply_to_message_id,
                       CASE WHEN message_id < 0 THEN 'outbound' ELSE 'inbound' END
                FROM telegram_messages
            """)
            await db.execute("DROP TABLE telegram_messages")
            await db.execute(
                "ALTER TABLE telegram_messages_new RENAME TO telegram_messages"
            )
            await db.commit()
            logger.info("telegram_messages table rebuilt with direction column")
    except Exception:
        logger.error("telegram_messages direction migration failed", exc_info=True)
        raise  # Don't continue with a potentially broken schema

    # Fix tool_registry CHECK constraint: add 'provider' to allowed tool_types.
    # SQLite cannot ALTER CHECK constraints, so rebuild the table.
    try:
        cursor = await db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='tool_registry'"
        )
        row = await cursor.fetchone()
        if row and "'provider'" not in (row[0] or ""):
            await db.execute("""
                CREATE TABLE tool_registry_new (
                    id               TEXT PRIMARY KEY,
                    name             TEXT NOT NULL UNIQUE,
                    category         TEXT NOT NULL,
                    description      TEXT NOT NULL,
                    tool_type        TEXT NOT NULL CHECK (tool_type IN (
                        'builtin', 'mcp', 'script', 'workflow', 'proposed', 'provider'
                    )),
                    provider         TEXT,
                    cost_tier        TEXT CHECK (cost_tier IN ('free', 'cheap', 'moderate', 'expensive', NULL)),
                    success_rate     REAL,
                    avg_latency_ms   REAL,
                    last_used_at     TEXT,
                    usage_count      INTEGER NOT NULL DEFAULT 0,
                    created_at       TEXT NOT NULL,
                    metadata         TEXT,
                    updated_at       TEXT
                )
            """)
            await db.execute("""
                INSERT INTO tool_registry_new
                    (id, name, category, description, tool_type, provider,
                     cost_tier, success_rate, avg_latency_ms, last_used_at,
                     usage_count, created_at, metadata, updated_at)
                SELECT id, name, category, description, tool_type, provider,
                       cost_tier, success_rate, avg_latency_ms, last_used_at,
                       usage_count, created_at, metadata, updated_at
                FROM tool_registry
            """)
            await db.execute("DROP TABLE tool_registry")
            await db.execute("ALTER TABLE tool_registry_new RENAME TO tool_registry")
            await db.commit()
            logger.info("tool_registry table rebuilt with 'provider' tool_type")
    except Exception:
        logger.error("tool_registry CHECK constraint migration failed", exc_info=True)

    # Fix outreach_history CHECK constraint: add 'approval' category for
    # autonomous CLI approval prompts that route to the Approvals supergroup
    # topic.  SQLite cannot ALTER CHECK constraints, so rebuild the table
    # following the same pattern as tool_registry above.  Idempotent: the
    # rebuild is skipped if the stored DDL already contains the specific
    # trailing fragment 'digest', 'surplus', 'approval' — matching on the
    # exact fragment rather than a loose "approval" substring so future
    # unrelated columns named `approval_*` don't accidentally skip the
    # rebuild on upgrade paths.
    _APPROVAL_FRAGMENT = "'digest', 'surplus', 'approval'"
    try:
        cursor = await db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='outreach_history'"
        )
        row = await cursor.fetchone()
        if row and _APPROVAL_FRAGMENT not in (row[0] or ""):
            await db.execute("""
                CREATE TABLE outreach_history_new (
                    id                  TEXT PRIMARY KEY,
                    person_id           TEXT,
                    signal_type         TEXT NOT NULL,
                    topic               TEXT NOT NULL,
                    category            TEXT NOT NULL CHECK (category IN (
                        'blocker', 'alert', 'finding', 'insight', 'opportunity',
                        'digest', 'surplus', 'approval'
                    )),
                    salience_score      REAL NOT NULL,
                    channel             TEXT NOT NULL,
                    message_content     TEXT NOT NULL,
                    drive_alignment     TEXT,
                    labeled_surplus     INTEGER DEFAULT 0,
                    content_hash        TEXT,
                    delivery_id         TEXT,
                    delivered_at        TEXT,
                    opened_at           TEXT,
                    user_response       TEXT,
                    action_taken        TEXT,
                    engagement_outcome  TEXT CHECK (engagement_outcome IN (
                        'useful', 'not_useful', 'ambivalent', 'ignored', NULL
                    )),
                    engagement_signal   TEXT,
                    prediction_error    REAL,
                    created_at          TEXT NOT NULL
                )
            """)
            await db.execute("""
                INSERT INTO outreach_history_new
                    (id, person_id, signal_type, topic, category, salience_score,
                     channel, message_content, drive_alignment, labeled_surplus,
                     content_hash, delivery_id, delivered_at, opened_at,
                     user_response, action_taken, engagement_outcome,
                     engagement_signal, prediction_error, created_at)
                SELECT
                     id, person_id, signal_type, topic, category, salience_score,
                     channel, message_content, drive_alignment, labeled_surplus,
                     content_hash, delivery_id, delivered_at, opened_at,
                     user_response, action_taken, engagement_outcome,
                     engagement_signal, prediction_error, created_at
                FROM outreach_history
            """)
            await db.execute("DROP TABLE outreach_history")
            await db.execute(
                "ALTER TABLE outreach_history_new RENAME TO outreach_history"
            )
            # Recreate indexes that lived on outreach_history (DROP TABLE
            # removes them).  These must stay in sync with INDEXES in
            # _tables.py; if you add a new outreach_history index there,
            # add it here too.
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_channel "
                "ON outreach_history(channel)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_category "
                "ON outreach_history(category)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_delivered "
                "ON outreach_history(delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_outcome "
                "ON outreach_history(engagement_outcome)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_dedup "
                "ON outreach_history(signal_type, topic, category, delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_content_hash "
                "ON outreach_history(signal_type, category, content_hash, delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_person "
                "ON outreach_history(person_id)"
            )
            await db.commit()
            logger.info("outreach_history table rebuilt with 'approval' category")
    except Exception:
        logger.error(
            "outreach_history CHECK constraint migration failed", exc_info=True,
        )

    # Add 'content' category for content pipeline drafts routed to the
    # Content Review supergroup topic.  Same rebuild pattern as approval above.
    _CONTENT_FRAGMENT = "'approval', 'content'"
    try:
        cursor = await db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='outreach_history'"
        )
        row = await cursor.fetchone()
        if row and _CONTENT_FRAGMENT not in (row[0] or ""):
            await db.execute("""
                CREATE TABLE outreach_history_new (
                    id                  TEXT PRIMARY KEY,
                    person_id           TEXT,
                    signal_type         TEXT NOT NULL,
                    topic               TEXT NOT NULL,
                    category            TEXT NOT NULL CHECK (category IN (
                        'blocker', 'alert', 'finding', 'insight', 'opportunity',
                        'digest', 'surplus', 'approval', 'content'
                    )),
                    salience_score      REAL NOT NULL,
                    channel             TEXT NOT NULL,
                    message_content     TEXT NOT NULL,
                    drive_alignment     TEXT,
                    labeled_surplus     INTEGER DEFAULT 0,
                    content_hash        TEXT,
                    delivery_id         TEXT,
                    delivered_at        TEXT,
                    opened_at           TEXT,
                    user_response       TEXT,
                    action_taken        TEXT,
                    engagement_outcome  TEXT CHECK (engagement_outcome IN (
                        'useful', 'not_useful', 'ambivalent', 'ignored', NULL
                    )),
                    engagement_signal   TEXT,
                    prediction_error    REAL,
                    created_at          TEXT NOT NULL
                )
            """)
            await db.execute("""
                INSERT INTO outreach_history_new
                    (id, person_id, signal_type, topic, category, salience_score,
                     channel, message_content, drive_alignment, labeled_surplus,
                     content_hash, delivery_id, delivered_at, opened_at,
                     user_response, action_taken, engagement_outcome,
                     engagement_signal, prediction_error, created_at)
                SELECT
                     id, person_id, signal_type, topic, category, salience_score,
                     channel, message_content, drive_alignment, labeled_surplus,
                     content_hash, delivery_id, delivered_at, opened_at,
                     user_response, action_taken, engagement_outcome,
                     engagement_signal, prediction_error, created_at
                FROM outreach_history
            """)
            await db.execute("DROP TABLE outreach_history")
            await db.execute(
                "ALTER TABLE outreach_history_new RENAME TO outreach_history"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_channel "
                "ON outreach_history(channel)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_category "
                "ON outreach_history(category)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_delivered "
                "ON outreach_history(delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_outcome "
                "ON outreach_history(engagement_outcome)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_dedup "
                "ON outreach_history(signal_type, topic, category, delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_content_hash "
                "ON outreach_history(signal_type, category, content_hash, delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_person "
                "ON outreach_history(person_id)"
            )
            await db.commit()
            logger.info("outreach_history table rebuilt with 'content' category")
    except Exception:
        logger.error(
            "outreach_history CHECK constraint migration (content) failed",
            exc_info=True,
        )

    # Add 'notification' category for ego notifications routed through the
    # outreach pipeline without approval gate.  Same rebuild pattern as above.
    _NOTIFICATION_FRAGMENT = "'content', 'notification'"
    try:
        cursor = await db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='outreach_history'"
        )
        row = await cursor.fetchone()
        if row and _NOTIFICATION_FRAGMENT not in (row[0] or ""):
            await db.execute("""
                CREATE TABLE outreach_history_new (
                    id                  TEXT PRIMARY KEY,
                    person_id           TEXT,
                    signal_type         TEXT NOT NULL,
                    topic               TEXT NOT NULL,
                    category            TEXT NOT NULL CHECK (category IN (
                        'blocker', 'alert', 'finding', 'insight', 'opportunity',
                        'digest', 'surplus', 'approval', 'content', 'notification'
                    )),
                    salience_score      REAL NOT NULL,
                    channel             TEXT NOT NULL,
                    message_content     TEXT NOT NULL,
                    drive_alignment     TEXT,
                    labeled_surplus     INTEGER DEFAULT 0,
                    content_hash        TEXT,
                    delivery_id         TEXT,
                    delivered_at        TEXT,
                    opened_at           TEXT,
                    user_response       TEXT,
                    action_taken        TEXT,
                    engagement_outcome  TEXT CHECK (engagement_outcome IN (
                        'useful', 'not_useful', 'ambivalent', 'ignored', NULL
                    )),
                    engagement_signal   TEXT,
                    prediction_error    REAL,
                    created_at          TEXT NOT NULL
                )
            """)
            await db.execute("""
                INSERT INTO outreach_history_new
                    (id, person_id, signal_type, topic, category, salience_score,
                     channel, message_content, drive_alignment, labeled_surplus,
                     content_hash, delivery_id, delivered_at, opened_at,
                     user_response, action_taken, engagement_outcome,
                     engagement_signal, prediction_error, created_at)
                SELECT
                     id, person_id, signal_type, topic, category, salience_score,
                     channel, message_content, drive_alignment, labeled_surplus,
                     content_hash, delivery_id, delivered_at, opened_at,
                     user_response, action_taken, engagement_outcome,
                     engagement_signal, prediction_error, created_at
                FROM outreach_history
            """)
            await db.execute("DROP TABLE outreach_history")
            await db.execute(
                "ALTER TABLE outreach_history_new RENAME TO outreach_history"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_channel "
                "ON outreach_history(channel)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_category "
                "ON outreach_history(category)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_delivered "
                "ON outreach_history(delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_outcome "
                "ON outreach_history(engagement_outcome)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_dedup "
                "ON outreach_history(signal_type, topic, category, delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_content_hash "
                "ON outreach_history(signal_type, category, content_hash, delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_person "
                "ON outreach_history(person_id)"
            )
            await db.commit()
            logger.info("outreach_history table rebuilt with 'notification' category")
    except Exception:
        logger.error(
            "outreach_history CHECK constraint migration (notification) failed",
            exc_info=True,
        )

    # WS-2 P1b (f/u 54e0fa72): make the engagement_outcome CHECK actually
    # enforce.  The original constraint `IN (..., NULL)` is a no-op — SQL
    # three-valued logic makes every non-matching value compare NULL, which
    # PASSES a CHECK — so writers drifted the vocabulary for months (live
    # census: acknowledged/acted_on/'' rows on an "enforced" column).  Same
    # rebuild pattern as above.  The category CHECK text is copied VERBATIM
    # from the 'notification' rebuild — the three probes above match on
    # exact DDL fragments, and changing that text would re-trigger an older
    # rebuild on next boot and undo this one.  The copy normalizes drift:
    # legacy 'replied' (MCP passthrough) maps to 'useful'; '' and unknown
    # junk (writable only because the CHECK never enforced) become NULL.
    _ENGAGED_FRAGMENT = "'engaged'"
    _CANONICAL_OUTCOMES_SQL = (
        "'useful', 'engaged', 'acted_on', 'acknowledged', "
        "'not_useful', 'ambivalent', 'ignored'"
    )
    try:
        cursor = await db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='outreach_history'"
        )
        row = await cursor.fetchone()
        if row and _ENGAGED_FRAGMENT not in (row[0] or ""):
            # Clean up an orphaned temp table from any prior failed rebuild
            await db.execute("DROP TABLE IF EXISTS outreach_history_new")
            await db.execute("""
                CREATE TABLE outreach_history_new (
                    id                  TEXT PRIMARY KEY,
                    person_id           TEXT,
                    signal_type         TEXT NOT NULL,
                    topic               TEXT NOT NULL,
                    category            TEXT NOT NULL CHECK (category IN (
                        'blocker', 'alert', 'finding', 'insight', 'opportunity',
                        'digest', 'surplus', 'approval', 'content', 'notification'
                    )),
                    salience_score      REAL NOT NULL,
                    channel             TEXT NOT NULL,
                    message_content     TEXT NOT NULL,
                    drive_alignment     TEXT,
                    labeled_surplus     INTEGER DEFAULT 0,
                    content_hash        TEXT,
                    delivery_id         TEXT,
                    delivered_at        TEXT,
                    opened_at           TEXT,
                    user_response       TEXT,
                    action_taken        TEXT,
                    engagement_outcome  TEXT CHECK (
                        engagement_outcome IS NULL OR engagement_outcome IN (
                        'useful', 'engaged', 'acted_on', 'acknowledged',
                        'not_useful', 'ambivalent', 'ignored'
                    )),
                    engagement_signal   TEXT,
                    prediction_error    REAL,
                    created_at          TEXT NOT NULL
                )
            """)
            await db.execute(f"""
                INSERT INTO outreach_history_new
                    (id, person_id, signal_type, topic, category, salience_score,
                     channel, message_content, drive_alignment, labeled_surplus,
                     content_hash, delivery_id, delivered_at, opened_at,
                     user_response, action_taken, engagement_outcome,
                     engagement_signal, prediction_error, created_at)
                SELECT
                     id, person_id, signal_type, topic, category, salience_score,
                     channel, message_content, drive_alignment, labeled_surplus,
                     content_hash, delivery_id, delivered_at, opened_at,
                     user_response, action_taken,
                     CASE
                         WHEN engagement_outcome IN ({_CANONICAL_OUTCOMES_SQL})
                             THEN engagement_outcome
                         WHEN engagement_outcome = 'replied' THEN 'useful'
                         ELSE NULL
                     END,
                     engagement_signal, prediction_error, created_at
                FROM outreach_history
            """)  # noqa: S608 — interpolant is a module-local literal constant
            await db.execute("DROP TABLE outreach_history")
            await db.execute(
                "ALTER TABLE outreach_history_new RENAME TO outreach_history"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_channel "
                "ON outreach_history(channel)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_category "
                "ON outreach_history(category)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_delivered "
                "ON outreach_history(delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_outcome "
                "ON outreach_history(engagement_outcome)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_dedup "
                "ON outreach_history(signal_type, topic, category, delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_content_hash "
                "ON outreach_history(signal_type, category, content_hash, delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_person "
                "ON outreach_history(person_id)"
            )
            await db.commit()
            logger.info(
                "outreach_history table rebuilt with enforcing engagement_outcome CHECK"
            )
    except Exception:
        logger.error(
            "outreach_history CHECK constraint migration (engagement_outcome) failed",
            exc_info=True,
        )

    # Add 'marketing' category so the marketing campaign's tick digest routes to
    # its own "Marketing" supergroup topic (never the shared Morning Reports
    # topic that 'digest' lands in).  Rebuild #5, appended AFTER the enforcing
    # engagement rebuild (#4) so this becomes the FINAL DDL — it therefore
    # carries the ENFORCING engagement CHECK ('engaged' + IS NULL OR ...) and
    # preserves every earlier category-probe fragment VERBATIM, or an older
    # rebuild re-fires next boot (see test_final_ddl_preserves_all_chain_probe_
    # fragments).  Probe on the exact trailing pair 'notification', 'marketing'.
    # By the time this runs the engagement rebuild has already normalized
    # engagement_outcome, so a straight column copy is safe.
    _MARKETING_FRAGMENT = "'notification', 'marketing'"
    try:
        cursor = await db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='outreach_history'"
        )
        row = await cursor.fetchone()
        if row and _MARKETING_FRAGMENT not in (row[0] or ""):
            # Clean up an orphaned temp table from any prior failed rebuild
            await db.execute("DROP TABLE IF EXISTS outreach_history_new")
            await db.execute("""
                CREATE TABLE outreach_history_new (
                    id                  TEXT PRIMARY KEY,
                    person_id           TEXT,
                    signal_type         TEXT NOT NULL,
                    topic               TEXT NOT NULL,
                    category            TEXT NOT NULL CHECK (category IN (
                        'blocker', 'alert', 'finding', 'insight', 'opportunity',
                        'digest', 'surplus', 'approval', 'content', 'notification', 'marketing'
                    )),
                    salience_score      REAL NOT NULL,
                    channel             TEXT NOT NULL,
                    message_content     TEXT NOT NULL,
                    drive_alignment     TEXT,
                    labeled_surplus     INTEGER DEFAULT 0,
                    content_hash        TEXT,
                    delivery_id         TEXT,
                    delivered_at        TEXT,
                    opened_at           TEXT,
                    user_response       TEXT,
                    action_taken        TEXT,
                    engagement_outcome  TEXT CHECK (
                        engagement_outcome IS NULL OR engagement_outcome IN (
                        'useful', 'engaged', 'acted_on', 'acknowledged',
                        'not_useful', 'ambivalent', 'ignored'
                    )),
                    engagement_signal   TEXT,
                    prediction_error    REAL,
                    created_at          TEXT NOT NULL
                )
            """)
            # Copy over the live↔rebuild column INTERSECTION (drift-safe). If the
            # live table carries a column this rebuild target lacks — e.g. a
            # concurrent schema-bearing branch added one — _intersection_copy
            # RAISES instead of silently dropping it; the enclosing try/except then
            # keeps the ORIGINAL table intact (recoverable) and the rebuild
            # self-heals once this CREATE is corrected to match the canonical
            # _tables.py DDL. By the time this block runs, rebuild #4 has already
            # normalized engagement_outcome under the enforcing CHECK, so the
            # straight column copy is clean.
            await _intersection_copy(
                db, src="outreach_history", dst="outreach_history_new"
            )
            await db.execute("DROP TABLE outreach_history")
            await db.execute(
                "ALTER TABLE outreach_history_new RENAME TO outreach_history"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_channel "
                "ON outreach_history(channel)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_category "
                "ON outreach_history(category)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_delivered "
                "ON outreach_history(delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_outcome "
                "ON outreach_history(engagement_outcome)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_dedup "
                "ON outreach_history(signal_type, topic, category, delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_content_hash "
                "ON outreach_history(signal_type, category, content_hash, delivered_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outreach_person "
                "ON outreach_history(person_id)"
            )
            await db.commit()
            logger.info("outreach_history table rebuilt with 'marketing' category")
    except Exception:
        logger.error(
            "outreach_history CHECK constraint migration (marketing) failed",
            exc_info=True,
        )

    # Memory photographic: extraction watermark tracking on cc_sessions
    await _try_alter(db,
        "ALTER TABLE cc_sessions ADD COLUMN last_extracted_at TEXT",
        "cc_sessions.last_extracted_at")
    await _try_alter(db,
        "ALTER TABLE cc_sessions ADD COLUMN last_extracted_line INTEGER DEFAULT 0",
        "cc_sessions.last_extracted_line")
    # Incremental transcript resume: byte offset of the START of line
    # last_extracted_line. NULLable, NO default — NULL means "never computed"
    # → the reader falls back to a full scan from byte 0 once, then populates.
    await _try_alter(db,
        "ALTER TABLE cc_sessions ADD COLUMN last_extracted_byte INTEGER",
        "cc_sessions.last_extracted_byte")
    # Per-device voice-session attribution: the satellite (device) id is hashed
    # into the uuid5 session id and otherwise dropped. NULLable, NO default —
    # NULL = unknown device (historical rows / a writer that passed none);
    # captured on a voice session's FIRST registration. Powers the optional
    # per_device scope of voice_recency_resume; the default (global) ignores it.
    await _try_alter(db,
        "ALTER TABLE cc_sessions ADD COLUMN satellite_id TEXT",
        "cc_sessions.satellite_id")

    # Memory photographic: expand memory_links CHECK constraint to support
    # typed relationships from conversation extraction (discussed_in,
    # evaluated_for, decided, etc.).  SQLite can't ALTER CHECK constraints,
    # so we rebuild the table following the established pattern.
    try:
        cursor = await db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_links'"
        )
        row = await cursor.fetchone()
        if row and "'discussed_in'" not in (row[0] or ""):
            await db.execute("""
                CREATE TABLE memory_links_new (
                    source_id   TEXT NOT NULL,
                    target_id   TEXT NOT NULL,
                    link_type   TEXT NOT NULL CHECK (
                        link_type IN (
                            'supports','contradicts','extends','elaborates',
                            'discussed_in','evaluated_for','decided',
                            'action_item_for','categorized_as','related_to',
                            'succeeded_by','preceded_by'
                        )
                    ),
                    strength    REAL NOT NULL DEFAULT 0.5,
                    created_at  TEXT NOT NULL,
                    PRIMARY KEY (source_id, target_id)
                )
            """)
            await db.execute("""
                INSERT INTO memory_links_new
                    (source_id, target_id, link_type, strength, created_at)
                SELECT source_id, target_id, link_type, strength, created_at
                FROM memory_links
            """)
            await db.execute("DROP TABLE memory_links")
            await db.execute(
                "ALTER TABLE memory_links_new RENAME TO memory_links"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_links_source "
                "ON memory_links(source_id)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_links_target "
                "ON memory_links(target_id)"
            )
            await db.commit()
            logger.info(
                "memory_links table rebuilt with expanded link types "
                "(discussed_in, evaluated_for, decided, etc.)"
            )
    except Exception:
        logger.error(
            "memory_links CHECK constraint migration failed", exc_info=True
        )

    # MW-2 (0082) edge-metadata on memory_links — classifier-verdict stamping
    # location (GROUNDWORK(mw-5-merge-gate)). Mirrored here because
    # create_all_tables runs _migrate_add_columns but NOT the numbered runner,
    # so an existing DB upgraded via the base path needs the columns too
    # (schema_both_build_paths). All NULLable, no backfill; NULL safe_for_boost
    # = boost-eligible (legacy default).
    await _try_alter(db,
        "ALTER TABLE memory_links ADD COLUMN proposed_type TEXT",
        "memory_links.proposed_type")
    await _try_alter(db,
        "ALTER TABLE memory_links ADD COLUMN confidence REAL",
        "memory_links.confidence")
    await _try_alter(db,
        "ALTER TABLE memory_links ADD COLUMN classifier TEXT",
        "memory_links.classifier")
    await _try_alter(db,
        "ALTER TABLE memory_links ADD COLUMN review_state TEXT",
        "memory_links.review_state")
    await _try_alter(db,
        "ALTER TABLE memory_links ADD COLUMN safe_for_boost INTEGER",
        "memory_links.safe_for_boost")

    # MW-3 (0083) entities: expand the entity_type CHECK with host/install/project
    # (§6.4 first-card classes) + add card-materialization columns
    # (summary_updated_at, summary_dirty). SQLite can't ALTER a CHECK, so rebuild.
    # Mirrored here because create_all_tables runs _migrate_add_columns but NOT the
    # numbered runner (schema_both_build_paths). Idempotency keys on the FULL new
    # signature (all three type literals AND both card columns) — not one token —
    # so a partially-upgraded table still completes. The row copy is a column-name
    # intersection (_intersection_copy): the two card columns are dst-only and take
    # DEFAULTs; a drift canary raises if the live table has a column the target
    # lacks. The destructive DROP+RENAME runs inside a SAVEPOINT so a post-DROP
    # failure ROLLS BACK to the intact table instead of committing its deletion
    # (this block is OUTSIDE the numbered runner's atomic txn — connection init
    # commits unconditionally, so without the savepoint a mid-rebuild failure would
    # permanently lose the table).
    try:
        cursor = await db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='entities'"
        )
        row = await cursor.fetchone()
        table_sql = (row[0] or "") if row else None
        if table_sql is not None:
            cursor = await db.execute("PRAGMA table_info(entities)")
            live_cols = {r[1] for r in await cursor.fetchall()}
            fully_migrated = all(
                t in table_sql for t in ("'host'", "'install'", "'project'")
            ) and {"summary_updated_at", "summary_dirty"} <= live_cols
            if not fully_migrated:
                # `DROP TABLE entities` auto-drops its secondary indexes+triggers
                # (recreating only idx_entities_norm would silently lose local
                # ones), and a dependent VIEW makes the RENAME itself fail under
                # the default legacy_alter_table=OFF. Capture indexes/triggers to
                # replay after the RENAME, and rename under legacy_alter_table=ON
                # so a view survives (SQLite's documented table-rebuild procedure).
                aux = await _capture_entity_aux(db)
                await db.execute("SAVEPOINT entities_rebuild")
                try:
                    # Inside the try so a SAVEPOINT failure can't leak the pragma
                    # ON into the later knowledge_units rebuild; every exit below
                    # (success, inner except) restores it OFF.
                    await db.execute("PRAGMA legacy_alter_table=ON")
                    await db.execute("DROP TABLE IF EXISTS entities_new")
                    await db.execute("""
                        CREATE TABLE entities_new (
                            entity_id   TEXT PRIMARY KEY,
                            name        TEXT NOT NULL,
                            norm_name   TEXT NOT NULL,
                            entity_type TEXT NOT NULL CHECK (entity_type IN (
                                'code_file','code_symbol','pr','commit',
                                'product','device','repo','subsystem','person','org','concept',
                                'host','install','project'
                            )),
                            summary     TEXT,
                            summary_updated_at TEXT,
                            summary_dirty INTEGER NOT NULL DEFAULT 0,
                            source      TEXT NOT NULL DEFAULT 'extracted',
                            status      TEXT NOT NULL DEFAULT 'active'
                                            CHECK (status IN ('active','merged','gone')),
                            merged_into TEXT,
                            created_at  TEXT NOT NULL,
                            updated_at  TEXT NOT NULL,
                            UNIQUE (norm_name, entity_type)
                        )
                    """)
                    await _intersection_copy(db, src="entities", dst="entities_new")
                    await db.execute("DROP TABLE entities")
                    await db.execute("ALTER TABLE entities_new RENAME TO entities")
                    await db.execute(
                        "CREATE INDEX IF NOT EXISTS idx_entities_norm ON entities(norm_name)"
                    )
                    await _replay_entity_aux(db, aux)
                    await db.execute("RELEASE entities_rebuild")
                    await db.execute("PRAGMA legacy_alter_table=OFF")
                    await db.commit()
                    logger.info(
                        "entities table rebuilt: +host/install/project types, +card columns"
                    )
                except BaseException:
                    # Restore entities to its pre-rebuild state — never leave the
                    # table deleted for the unconditional init commit to persist.
                    # BaseException, not Exception (Codex round-8): an
                    # asyncio.CancelledError landing in the DROP→RENAME window
                    # would otherwise skip this rollback and leave `entities`
                    # dropped inside an open savepoint on a caller-owned,
                    # possibly-reused connection.
                    with contextlib.suppress(Exception):
                        await db.execute("ROLLBACK TO entities_rebuild")
                        await db.execute("RELEASE entities_rebuild")
                    with contextlib.suppress(Exception):
                        await db.execute("PRAGMA legacy_alter_table=OFF")
                    raise
    except Exception:
        logger.error(
            "entities CHECK/card-column migration failed", exc_info=True
        )
        with contextlib.suppress(Exception):
            await db.execute("DROP TABLE IF EXISTS entities_new")
        # LOUD, not swallowed (Codex round-7): every entity read names the card
        # columns explicitly, so committing init with an unmigrated `entities`
        # would defer this failure to a runtime 'no such column' crash on the
        # write path. Match the numbered runner's posture — stop init here with
        # the actionable drift message; the savepoint above already restored
        # the pre-rebuild table, so nothing is lost or half-rebuilt.
        raise

    # Entity human-approval gate (0090): approved_at/approved_by on
    # entity_adjudications. Mirrored here because create_all_tables runs
    # _migrate_add_columns but NOT the numbered runner (schema_both_build_paths),
    # and — critically — the INDEXES pass that follows this function creates
    # idx_entity_adjud_approved ON entity_adjudications(verdict, approved_at). On a
    # legacy DB the table pre-exists WITHOUT these columns (CREATE TABLE IF NOT
    # EXISTS is a no-op), so without these ALTERs the index build crashes bootstrap
    # with 'no such column: approved_at' before the numbered runner ever runs (the
    # #1123/#1127 class). NULL = unreviewed; the apply path filters on approved_at
    # IS NOT NULL so no merge is ever auto-applied.
    await _try_alter(db,
        "ALTER TABLE entity_adjudications ADD COLUMN approved_at TEXT",
        "entity_adjudications.approved_at")
    await _try_alter(db,
        "ALTER TABLE entity_adjudications ADD COLUMN approved_by TEXT",
        "entity_adjudications.approved_by")

    # Bookmark fix: add source column to session_bookmarks
    await _try_alter(db,
        "ALTER TABLE session_bookmarks ADD COLUMN source TEXT NOT NULL DEFAULT 'auto'",
        "session_bookmarks.source")

    # Reference store: add UNIQUE(project_type, domain, concept) to knowledge_units.
    # SQLite cannot ALTER constraints, so rebuild the table.  Idempotent via
    # sql-text check for the UNIQUE fragment.  Pre-existing rows with duplicate
    # (project_type, domain, concept) are deduplicated via INSERT OR IGNORE —
    # the first row wins.
    try:
        cursor = await db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='knowledge_units'"
        )
        row = await cursor.fetchone()
        if row and "UNIQUE(project_type, domain, concept)" not in (row[0] or ""):
            # Clear any orphaned temp table from a prior failed/aborted attempt
            # so the rebuild is retry-safe (mirrors ego_proposals_rebuild).
            await db.execute("DROP TABLE IF EXISTS knowledge_units_new")
            # Rebuild target mirrors the canonical knowledge_units CREATE in
            # _tables.py (all 22 columns incl. source_pipeline/purpose/
            # ingestion_source/origin_class/secret_ref) so no column data is dropped; the
            # row copy is a runtime column-name intersection with OR IGNORE dedup
            # (first row per (project_type,domain,concept) wins). A drift canary
            # in _intersection_copy logs any live column this target lacks.
            await db.execute("""
                CREATE TABLE knowledge_units_new (
                    id               TEXT PRIMARY KEY,
                    project_type     TEXT NOT NULL,
                    domain           TEXT NOT NULL,
                    source_doc       TEXT NOT NULL,
                    source_platform  TEXT,
                    section_title    TEXT,
                    concept          TEXT NOT NULL,
                    body             TEXT NOT NULL,
                    relationships    TEXT,
                    caveats          TEXT,
                    tags             TEXT,
                    confidence       REAL DEFAULT 0.85,
                    source_date      TEXT,
                    ingested_at      TEXT NOT NULL,
                    qdrant_id        TEXT,
                    embedding_model  TEXT,
                    retrieved_count  INTEGER NOT NULL DEFAULT 0,
                    source_pipeline  TEXT,
                    purpose          TEXT,
                    ingestion_source TEXT,
                    origin_class     TEXT,
                    secret_ref       TEXT,
                    UNIQUE(project_type, domain, concept)
                )
            """)
            await _intersection_copy(
                db, src="knowledge_units", dst="knowledge_units_new", or_ignore=True
            )
            await db.execute("DROP TABLE knowledge_units")
            await db.execute(
                "ALTER TABLE knowledge_units_new RENAME TO knowledge_units"
            )
            await db.commit()
            logger.info(
                "knowledge_units table rebuilt with UNIQUE(project_type, domain, concept)"
            )
    except Exception:
        with contextlib.suppress(Exception):
            await db.execute("DROP TABLE IF EXISTS knowledge_units_new")
        logger.error(
            "knowledge_units UNIQUE constraint migration failed", exc_info=True
        )

    # Memory retrieval fix: add tags column to memory_fts (matches knowledge_fts).
    # FTS5 virtual tables can't be ALTERed — must rebuild via CREATE/COPY/DROP/RENAME.
    try:
        cursor = await db.execute("PRAGMA table_info(memory_fts)")
        cols = {row[1] for row in await cursor.fetchall()}
        if "tags" not in cols:
            await db.execute("""
                CREATE VIRTUAL TABLE memory_fts_new USING fts5(
                    memory_id UNINDEXED,
                    content,
                    source_type,
                    tags,
                    collection UNINDEXED,
                    tokenize='porter ascii'
                )
            """)
            await db.execute("""
                INSERT INTO memory_fts_new(memory_id, content, source_type, tags, collection)
                SELECT memory_id, content, source_type, '', collection
                FROM memory_fts
            """)
            await db.execute("DROP TABLE memory_fts")
            await db.execute("ALTER TABLE memory_fts_new RENAME TO memory_fts")
            await db.commit()
            logger.info("memory_fts rebuilt with tags column")
    except Exception:
        logger.warning("memory_fts tags migration skipped", exc_info=True)

    # Mail monitor paralegal/judge redesign
    await _try_alter(db,
        "ALTER TABLE processed_emails ADD COLUMN layer1_brief TEXT",
        "processed_emails.layer1_brief")
    await _try_alter(db,
        "ALTER TABLE processed_emails ADD COLUMN layer2_decision TEXT",
        "processed_emails.layer2_decision")

    # Session indexing: topic + keywords for structured session search
    await _try_alter(db,
        "ALTER TABLE cc_sessions ADD COLUMN topic TEXT DEFAULT ''",
        "cc_sessions.topic")
    await _try_alter(db,
        "ALTER TABLE cc_sessions ADD COLUMN keywords TEXT DEFAULT ''",
        "cc_sessions.keywords")

    # Campaigns: per-campaign schedule jitter (seconds) for randomized fire
    # times so campaign ticks are not perfectly periodic. NULL = no jitter.
    await _try_alter(db,
        "ALTER TABLE campaigns ADD COLUMN jitter_seconds INTEGER",
        "campaigns.jitter_seconds")

    # Memory rebalance: add memory_class column to memory_metadata for
    # rule/fact/reference classification with activation weight boost.
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN memory_class TEXT DEFAULT 'fact'",
        "memory_metadata.memory_class")

    # Memory rebalance: add provenance columns to pending_embeddings so the
    # recovery worker can reconstruct full Qdrant payloads (source, confidence,
    # session ID, transcript path, etc.) instead of losing this metadata.
    for col, col_type in [
        ("source", "TEXT"), ("confidence", "REAL"),
        ("source_session_id", "TEXT"), ("transcript_path", "TEXT"),
        ("source_line_range", "TEXT"), ("extraction_timestamp", "TEXT"),
        ("source_pipeline", "TEXT"),
    ]:
        await _try_alter(db,
            f"ALTER TABLE pending_embeddings ADD COLUMN {col} {col_type}",
            f"pending_embeddings.{col}")

    # Subsystem source tagging (Phase 1.5b): distinguish automated-subsystem
    # writes (ego/triage/reflection) from user-sourced memories so foreground
    # recall can default-filter the former. NULL = user-sourced.
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN source_subsystem TEXT",
        "memory_metadata.source_subsystem")
    await _try_alter(db,
        "ALTER TABLE pending_embeddings ADD COLUMN source_subsystem TEXT",
        "pending_embeddings.source_subsystem")

    # Memory rebalance: resolve expired observations whose TTL has passed
    # but weren't caught by the 24h scheduler (e.g., runtime was down).
    # Idempotent — UPDATE WHERE is a no-op once resolved.
    try:
        from datetime import UTC, datetime

        now = datetime.now(UTC).isoformat()
        cursor = await db.execute(
            "UPDATE observations SET resolved = 1, resolved_at = ?, "
            "resolution_notes = 'auto-expired (TTL, migration sweep)' "
            "WHERE resolved = 0 AND expires_at IS NOT NULL AND datetime(expires_at) < datetime(?)",
            (now, now),
        )
        expired_count = cursor.rowcount
        if expired_count:
            await db.commit()
            logger.info("Resolved %d expired observations (migration sweep)", expired_count)
    except Exception:
        logger.warning("Expired observation sweep skipped", exc_info=True)

    # 2026-04-18: Backfill expires_at on pre-TTL observations that have no
    # expiry despite belonging to a TTL-governed type, then resolve any whose
    # computed expiry is already past.  Also resolve stale persistent
    # observations (>60 days, low/medium priority).  Idempotent.
    try:
        from datetime import UTC, datetime, timedelta

        from genesis.db.crud.observations import _TTL_BY_TYPE, _TTL_PREFIX

        now = datetime.now(UTC)
        now_iso = now.isoformat()

        # Phase 1: backfill expires_at per type
        backfilled = 0
        for obs_type, ttl in _TTL_BY_TYPE.items():
            secs = int(ttl.total_seconds())
            cursor = await db.execute(
                "UPDATE observations SET expires_at = strftime('%Y-%m-%dT%H:%M:%S', created_at, ? || ' seconds') "
                "WHERE resolved = 0 AND expires_at IS NULL AND type = ?",
                (str(secs), obs_type),
            )
            backfilled += cursor.rowcount
        for prefix, ttl in _TTL_PREFIX:
            secs = int(ttl.total_seconds())
            cursor = await db.execute(
                "UPDATE observations SET expires_at = strftime('%Y-%m-%dT%H:%M:%S', created_at, ? || ' seconds') "
                "WHERE resolved = 0 AND expires_at IS NULL AND type LIKE ?",
                (str(secs), f"{prefix}%"),
            )
            backfilled += cursor.rowcount
        if backfilled:
            await db.commit()
            logger.info("Backfilled expires_at on %d pre-TTL observations", backfilled)

        # Phase 2: resolve any that are now past their backfilled expiry
        cursor = await db.execute(
            "UPDATE observations SET resolved = 1, resolved_at = ?, "
            "resolution_notes = 'auto-expired (TTL backfill)' "
            "WHERE resolved = 0 AND expires_at IS NOT NULL AND datetime(expires_at) < datetime(?)",
            (now_iso, now_iso),
        )
        newly_expired = cursor.rowcount
        if newly_expired:
            await db.commit()
            logger.info("Resolved %d observations past backfilled TTL", newly_expired)

        # Phase 3: resolve stale persistent-type observations (>60 days, low/medium)
        stale_cutoff = (now - timedelta(days=60)).isoformat()
        cursor = await db.execute(
            "UPDATE observations SET resolved = 1, resolved_at = ?, "
            "resolution_notes = 'auto-resolved (stale persistent, >60 days)' "
            "WHERE resolved = 0 AND expires_at IS NULL "
            "AND created_at < ? AND priority IN ('low', 'medium')",
            (now_iso, stale_cutoff),
        )
        stale_resolved = cursor.rowcount
        if stale_resolved:
            await db.commit()
            logger.info("Resolved %d stale persistent observations (>60d)", stale_resolved)
    except Exception:
        logger.warning("Observation TTL backfill migration skipped", exc_info=True)

    # Cost tracking: cost_known flag on cost_events
    await _try_alter(db,
        "ALTER TABLE cost_events ADD COLUMN cost_known INTEGER NOT NULL DEFAULT 1",
        "cost_events.cost_known")

    # Memory taxonomy: add wing/room columns to memory_metadata for
    # structural domain classification (MemPalace-inspired navigational retrieval).
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN wing TEXT",
        "memory_metadata.wing")
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN room TEXT",
        "memory_metadata.room")

    # MW-1 Tier-0 extraction judgment axes (0081_mw1_extraction_judgment).
    # These MUST be mirrored here (the base create_all_tables path) and not only
    # in the numbered migration: create_all_tables runs _migrate_add_columns but
    # NOT the numbered runner, so on an existing DB the CREATE TABLE is a no-op
    # and a create_all_tables→MemoryStore.store→create_metadata INSERT (e.g.
    # scripts/migrate_faiss_to_qdrant.py) would hit 'no such column: speech_act'
    # AFTER the Qdrant+FTS writes commit — a cross-store partial record. The
    # columns are unindexed, so the INDEXES-parity guard cannot catch this;
    # test_memory_metadata_base_path_upgrade does. schema_both_build_paths.
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN speech_act TEXT",
        "memory_metadata.speech_act")
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN speech_act_confidence REAL",
        "memory_metadata.speech_act_confidence")
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN assertion_provenance TEXT",
        "memory_metadata.assertion_provenance")
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN durability TEXT",
        "memory_metadata.durability")
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN expires_at TEXT",
        "memory_metadata.expires_at")
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN preference_domain TEXT",
        "memory_metadata.preference_domain")

    # Bi-temporal columns for temporal fact tracking (0010_bitemporal_memory)
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN valid_at TEXT",
        "memory_metadata.valid_at")
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN invalid_at TEXT",
        "memory_metadata.invalid_at")

    # 2026-04-14: Move critical_failure and software_error_spike to Micro only.
    # These are delta signals — they matter when they flip state, not as
    # persistent conditions driving hourly Light reflections.
    await db.execute(
        "UPDATE signal_weights SET feeds_depths = '[\"Micro\"]', "
        "current_weight = 0.70, initial_weight = 0.70 "
        "WHERE signal_name = 'critical_failure'"
    )
    await db.execute(
        "UPDATE signal_weights SET feeds_depths = '[\"Micro\"]' "
        "WHERE signal_name = 'software_error_spike'"
    )

    # 2026-04-14: Reduce Light floor from 6h to 3h.
    # 6h was never enforced (floor_seconds was unused in classifier).
    # Now that floor enforcement is active, 3h is appropriate for Light.
    await db.execute(
        "UPDATE depth_thresholds SET floor_seconds = 10800 "
        "WHERE depth_name = 'Light' AND floor_seconds = 21600"
    )

    # 2026-04-17: Signal redistribution — cc_version_changed to Micro-only.
    # (critical_failure and software_error_spike already migrated above.)
    await db.execute(
        "UPDATE signal_weights SET feeds_depths = '[\"Micro\"]', "
        "current_weight = 0.50, initial_weight = 0.50 "
        "WHERE signal_name = 'cc_version_changed'"
    )

    # 2026-04-17: New signals — cascade bridge + subsystem activity + ghost activation.
    # INSERT OR IGNORE so re-running is idempotent.
    _new_signals = [
        ("light_count_since_deep", "awareness_loop", 0.50, 0.50, 0.0, 1.0, '["Deep"]'),
        ("sentinel_activity", "sentinel", 0.60, 0.60, 0.0, 1.0, '["Micro"]'),
        ("guardian_activity", "guardian", 0.50, 0.50, 0.0, 1.0, '["Micro"]'),
        ("surplus_activity", "surplus", 0.45, 0.45, 0.0, 1.0, '["Micro"]'),
        ("autonomy_activity", "autonomy", 0.60, 0.60, 0.0, 1.0, '["Micro"]'),
        ("stale_pending_items", "cognitive_state", 0.35, 0.35, 0.0, 1.0, '["Micro"]'),
    ]
    for row in _new_signals:
        await db.execute(
            "INSERT OR IGNORE INTO signal_weights "
            "(signal_name, source_mcp, current_weight, initial_weight, min_weight, max_weight, feeds_depths) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            row,
        )

    # Fix: stale_pending_items was INSERT OR IGNORE'd above but the row already
    # existed from an earlier migration with ["Deep"]/0.45. UPDATE to the
    # intended ["Micro"]/0.35 values from the PR #65 scoring overhaul.
    await db.execute(
        "UPDATE signal_weights "
        "SET feeds_depths = '[\"Micro\"]', current_weight = 0.35, initial_weight = 0.35, "
        "    source_mcp = 'cognitive_state' "
        "WHERE signal_name = 'stale_pending_items'"
    )

    # Cross-session awareness: heartbeat table for real-time session tracking.
    # Separate from cc_sessions because hooks need simple fast UPSERT and
    # cc_sessions rows may not exist for direct user CC sessions.
    await db.execute("""
        CREATE TABLE IF NOT EXISTS session_heartbeats (
            cc_session_id   TEXT PRIMARY KEY,
            source_tag      TEXT NOT NULL DEFAULT 'foreground',
            model           TEXT,
            topic           TEXT,
            user_summary    TEXT,
            genesis_summary TEXT,
            updated_at      TEXT NOT NULL,
            client          TEXT
        )
    """)
    await _try_alter(
        db, "ALTER TABLE session_heartbeats ADD COLUMN client TEXT", "session_heartbeats.client",
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_heartbeat_updated "
        "ON session_heartbeats(updated_at)"
    )

    # Knowledge pipeline: source_pipeline, purpose, ingestion_source
    await _try_alter(db,
        "ALTER TABLE knowledge_units ADD COLUMN source_pipeline TEXT",
        "knowledge_units.source_pipeline")
    await _try_alter(db,
        "ALTER TABLE knowledge_units ADD COLUMN purpose TEXT",
        "knowledge_units.purpose")
    await _try_alter(db,
        "ALTER TABLE knowledge_units ADD COLUMN ingestion_source TEXT",
        "knowledge_units.ingestion_source")

    # Knowledge upload tracking table (dashboard file uploads).
    await db.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_uploads (
            id            TEXT PRIMARY KEY,
            filename      TEXT NOT NULL,
            file_path     TEXT NOT NULL,
            file_size     INTEGER NOT NULL,
            mime_type     TEXT,
            project_type  TEXT,
            domain        TEXT,
            purpose       TEXT,
            status        TEXT NOT NULL DEFAULT 'uploaded'
                          CHECK (status IN ('uploaded', 'processing', 'completed', 'failed')),
            error_message TEXT,
            unit_ids      TEXT,
            created_at    TEXT NOT NULL,
            completed_at  TEXT
        )
    """)

    # Knowledge upload chunk progress tracking
    await _try_alter(db,
        "ALTER TABLE knowledge_uploads ADD COLUMN chunks_total INTEGER",
        "knowledge_uploads.chunks_total")
    await _try_alter(db,
        "ALTER TABLE knowledge_uploads ADD COLUMN chunks_done INTEGER DEFAULT 0",
        "knowledge_uploads.chunks_done")

    # Ego proposals: rank, execution_plan, recurring columns added to
    # schema definition but missing migrations for existing tables.
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN rank INTEGER",
        "ego_proposals.rank")
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN execution_plan TEXT",
        "ego_proposals.execution_plan")
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN recurring INTEGER DEFAULT 0",
        "ego_proposals.recurring")

    # Approval resume tracking — atomic consumed_at column
    await _try_alter(db,
        "ALTER TABLE approval_requests ADD COLUMN consumed_at TEXT",
        "approval_requests.consumed_at")

    # Follow-up verification audit trail
    await _try_alter(db,
        "ALTER TABLE follow_ups ADD COLUMN verified_at TEXT",
        "follow_ups.verified_at")
    await _try_alter(db,
        "ALTER TABLE follow_ups ADD COLUMN verification_notes TEXT",
        "follow_ups.verification_notes")

    # Procedure provenance tracking
    await _try_alter(db,
        "ALTER TABLE procedural_memory ADD COLUMN source TEXT",
        "procedural_memory.source")
    await _try_alter(db,
        "ALTER TABLE procedural_memory ADD COLUMN promotion_history TEXT",
        "procedural_memory.promotion_history")

    # Proactive procedure hook: BLOB of the principle embedding (qwen3-embedding
    # 1024 floats packed as little-endian float32 = 4096 bytes). Read at hook
    # fire time to compute cosine similarity vs the prompt embedding without
    # re-embedding stored principles. Forward-only — existing rows stay NULL
    # until re-extracted; the hook skips NULL rows.
    await _try_alter(db,
        "ALTER TABLE procedural_memory ADD COLUMN principle_embedding BLOB",
        "procedural_memory.principle_embedding")

    # C-honest: contextual-surfacing counter (proactive hook / tool advisor).
    # Honest loop-closure funnel observability ONLY — NOT read by the promoter
    # (which reads invocation_count), so passive surfacing can never promote an
    # unproven draft. Existing rows backfill via DEFAULT 0. Numbered migration
    # 0039 also adds this; both are idempotent (_try_alter suppresses dup-column).
    await _try_alter(db,
        "ALTER TABLE procedural_memory ADD COLUMN surfaced_count INTEGER NOT NULL DEFAULT 0",
        "procedural_memory.surfaced_count")

    # Lessons as data: a lesson row's trigger_spec and authorship record (both
    # JSON, NULL on an earned procedure). Here as well as in the base table
    # because bootstrap seeds procedures before numbered migrations run.
    await _try_alter(db,
        "ALTER TABLE procedural_memory ADD COLUMN trigger_spec TEXT",
        "procedural_memory.trigger_spec")
    await _try_alter(db,
        "ALTER TABLE procedural_memory ADD COLUMN lesson TEXT",
        "procedural_memory.lesson")
    # The session that created the row, set once at insert (#4717). Mirrored in
    # migration 20261116034039_procedural_created_session_id for the runner.
    await _try_alter(db,
        "ALTER TABLE procedural_memory ADD COLUMN created_session_id TEXT",
        "procedural_memory.created_session_id")

    # Rebuild cognitive_state table if CHECK constraint lacks resilience_degradation.
    # SQLite can't ALTER CHECK constraints — requires table rebuild.
    await _migrate_cognitive_state_check(db)

    # Task intake gate: add intake_token column to task_states
    await _try_alter(db,
        "ALTER TABLE task_states ADD COLUMN intake_token TEXT",
        "task_states.intake_token")

    # Task intake gate: intake_tokens table (idempotent via IF NOT EXISTS)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS intake_tokens (
            token            TEXT PRIMARY KEY,
            created_at       TEXT NOT NULL,
            expires_at       TEXT NOT NULL,
            consumed_at      TEXT,
            task_id          TEXT
        )
    """)

    # Task intake gate: BEFORE INSERT trigger enforces valid intake token
    # Note: datetime() wrapper normalizes ISO/SQLite format differences
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS enforce_intake_token
        BEFORE INSERT ON task_states
        WHEN NEW.intake_token IS NULL OR NOT EXISTS (
            SELECT 1 FROM intake_tokens
            WHERE token = NEW.intake_token
              AND consumed_at IS NULL
              AND datetime(expires_at) > datetime('now')
        )
        BEGIN
            SELECT RAISE(ABORT, 'Task requires valid intake token. Use /task skill.');
        END
    """)

    # Task intake gate: AFTER INSERT trigger atomically consumes the token
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS consume_intake_token
        AFTER INSERT ON task_states
        WHEN NEW.intake_token IS NOT NULL
        BEGIN
            UPDATE intake_tokens
               SET consumed_at = datetime('now'),
                   task_id = NEW.task_id
             WHERE token = NEW.intake_token;
        END
    """)

    # #2426: a credential unit names its held-out value by secret_ref (a random
    # id of a reference_secrets row). The column is added here as well as in
    # migration 20261105043443_reference_secrets because INDEXES (built right
    # after this function) indexes it, and the triggers below read it.
    await _try_alter(db,
        "ALTER TABLE knowledge_units ADD COLUMN secret_ref TEXT",
        "knowledge_units.secret_ref")
    # A reference_secrets table created before the description was held out.
    await _try_alter(db,
        "ALTER TABLE reference_secrets ADD COLUMN detail TEXT",
        "reference_secrets.detail")
    # And before a credential's caller metadata was held with it (#2426;
    # migration 20261111230000_reference_secrets_meta adds the same column).
    await _try_alter(db,
        "ALTER TABLE reference_secrets ADD COLUMN meta TEXT",
        "reference_secrets.meta")
    # A credential's name identity (#2426), indexed by INDEXES; migration
    # 20261115060803_credential_name_hash adds the same columns and backfills them.
    await _try_alter(db,
        "ALTER TABLE knowledge_units ADD COLUMN name_hash TEXT",
        "knowledge_units.name_hash")
    await _try_alter(db,
        "ALTER TABLE knowledge_units ADD COLUMN name_origin TEXT",
        "knowledge_units.name_origin")
    # The secret_ref triggers: no credential unit without its secret row, and a
    # secret row dies when no unit names it any more, however the unit is
    # deleted or repointed (a raw SQL delete, a cleanup script). Triggers, not a
    # foreign key: MCP connections run with foreign_keys off.
    from genesis.db.crud.knowledge import credential_body_trigger_ddl, secret_ref_trigger_ddl

    for ddl in secret_ref_trigger_ddl():
        await db.execute(ddl)
    # #2426: and a credential body that carries its value is refused by the
    # database itself, so a writer that runs no current code (a process started
    # before this change, a script, raw SQL) cannot index it. The same DDL ships
    # in migration 20261105043443_reference_secrets; tests pin the two in parity.
    for ddl in credential_body_trigger_ddl():
        await db.execute(ddl)

    # Fix: user_goal_staleness was seeded with ["Micro","Light"] but is a
    # strategic-level signal that generates noise at Micro depth (72 identical
    # anomaly observations in 7 days).  Scope to Light only.
    await db.execute(
        "UPDATE signal_weights SET feeds_depths = '[\"Light\"]' "
        "WHERE signal_name = 'user_goal_staleness'"
    )

    # Fix: user_session_pattern is a behavioral signal that produces noise at
    # Micro depth (persistent ~0.53 value drives 55% of Micro triggers with
    # zero actionable insight).  Scope to Light only — Light can reason about
    # behavioral patterns; Micro should focus on operational health.
    await db.execute(
        "UPDATE signal_weights SET feeds_depths = '[\"Light\"]' "
        "WHERE signal_name = 'user_session_pattern'"
    )

    # Ego proposals: memory_basis column for non-obvious memory attribution.
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN memory_basis TEXT DEFAULT ''",
        "ego_proposals.memory_basis")

    # Ego proposals: fix CHECK constraint to include 'tabled'/'withdrawn'.
    # Migration 0007 was bypassed because the column additions above ran first,
    # causing 0007's idempotency check (``if 'rank' in cols``) to skip the
    # table rebuild.  This defensive path ensures the constraint is correct
    # even if the versioned migration (0012) hasn't run yet.
    await _migrate_ego_proposals_status_check(db)

    # Awareness ticks: dispatched flag so floor/ceiling checks only count
    # ticks where a reflection was actually dispatched (not throttled/failed).
    # Read the column list BEFORE the ALTER: once the column exists, the
    # awareness loop owns dispatched. A throttled or gate-blocked tick stays
    # 0, and create_all_tables runs on every boot (#6073).
    cursor = await db.execute("PRAGMA table_info(awareness_ticks)")
    tick_columns = {row[1] for row in await cursor.fetchall()}
    dispatched_missing = "dispatched" not in tick_columns
    await _try_alter(db,
        "ALTER TABLE awareness_ticks ADD COLUMN dispatched INTEGER NOT NULL DEFAULT 0",
        "awareness_ticks.dispatched")
    # First deploy only: treat pre-column ticks as dispatched so the floor
    # does not see a burst of DEEP reflections. Later boots must leave
    # dispatched alone.
    if dispatched_missing:
        with contextlib.suppress(Exception):
            await db.execute(
                "UPDATE awareness_ticks SET dispatched = 1 "
                "WHERE classified_depth IS NOT NULL AND dispatched = 0"
            )
    # Close the write transaction on every boot, including one that already
    # has the column. The writes above (from the observations sweep onward)
    # open it, and nothing after this point may run while that lock is held
    # (#6073).
    with contextlib.suppress(Exception):
        await db.commit()

    # Phase 1.5: backfill memory_metadata for memories that predate the table.
    # New memories write metadata at store time, but pre-existing memories
    # lack rows. Without backfill, the "recent" dashboard view is empty.
    # It must run before the legacy data migrations (d0008 deletes Qdrant points
    # that have no metadata row), so it stays here until its data migration
    # (d20261229000718) has recorded it unnecessary once; later boots skip it and
    # its full memory_fts count (134 s on a saturated disk). The orphaned
    # memory_links purge runs in the maintenance cleanup (surplus/jobs/gates.py).
    if not await _memory_metadata_backfill_settled(db):
        await _migrate_backfill_memory_metadata(db)

    # Ego proposals: realist gate annotations (dreamer/realist architecture).
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN realist_verdict TEXT",
        "ego_proposals.realist_verdict")
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN realist_reasoning TEXT",
        "ego_proposals.realist_reasoning")

    # Ego proposals: ego_source for cross-ego isolation.
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN ego_source TEXT",
        "ego_proposals.ego_source")

    # Ego proposals: goal_id FK to user_goals — enables goal-proposal
    # linkage and the progress feedback loop in _ego_dispatch_on_end.
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN goal_id TEXT",
        "ego_proposals.goal_id")

    # Ego cycles: ego_source so dashboard can show which ego ran each cycle.
    await _try_alter(db,
        "ALTER TABLE ego_cycles ADD COLUMN ego_source TEXT",
        "ego_cycles.ego_source")

    # Surplus insights: consumed_at so reflection can mark promoted insights
    # as processed without losing the 'promoted' status.
    await _try_alter(db,
        "ALTER TABLE surplus_insights ADD COLUMN consumed_at TEXT",
        "surplus_insights.consumed_at")

    # Capability map: previous_confidence for trend detection.
    await _try_alter(db,
        "ALTER TABLE capability_map ADD COLUMN previous_confidence REAL",
        "capability_map.previous_confidence")

    # Dream cycle: deprecated flag and run_id on memory_metadata (PR #359).
    # Migration 0018 adds these for existing DBs via numbered migration, but
    # _migrate_add_columns must also include them so create_all_tables can
    # create the idx_memory_meta_deprecated index on existing DBs.
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN deprecated INTEGER NOT NULL DEFAULT 0",
        "memory_metadata.deprecated")
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN dream_cycle_run_id TEXT",
        "memory_metadata.dream_cycle_run_id")

    # Dream merge link rewiring: authoritative deprecation timestamp used to age
    # out a soft-deleted original's stale links after the rollback window (the
    # synthesis's created_at is unreliable — store()'s exact-dedup can return an
    # old pre-existing memory). NULL for non-dream deprecations.
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN deprecated_at TEXT",
        "memory_metadata.deprecated_at")

    # Memory supersession: track which memory replaced this one (PR #551+).
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN superseded_by TEXT",
        "memory_metadata.superseded_by")
    await _try_alter(db,
        "ALTER TABLE memory_metadata ADD COLUMN superseded_at TEXT",
        "memory_metadata.superseded_at")

    # Observation de-escalation: track how many times an observation has
    # been surfaced (morning report, dashboard, critical alerting).
    await _try_alter(db,
        "ALTER TABLE observations ADD COLUMN surfaced_count INTEGER NOT NULL DEFAULT 0",
        "observations.surfaced_count")

    # World model tables: user goals and contacts for ego world model.
    await _migrate_world_model_tables(db)

    # Unified cognitive loop: ego cycle outcomes for the Learn phase.
    # Tracks focus selection decisions and cycle results for feedback.
    await db.execute("""
        CREATE TABLE IF NOT EXISTS ego_cycle_outcomes (
            cycle_id            TEXT PRIMARY KEY,
            focus_type          TEXT NOT NULL,
            focus_id            TEXT,
            num_proposals       INTEGER DEFAULT 0,
            num_dispatches      INTEGER DEFAULT 0,
            assessment          TEXT,
            signals_consumed    TEXT,
            perception_rationale TEXT,
            perceive_cost_usd   REAL DEFAULT 0.0,
            created_at          TEXT NOT NULL
        )
    """)

    # Self-learning validation gate: watermarks table + procedural_memory columns.
    await db.execute("""
        CREATE TABLE IF NOT EXISTS task_type_watermarks (
            task_type            TEXT PRIMARY KEY,
            best_outcome         TEXT NOT NULL,
            best_outcome_at      TEXT NOT NULL,
            total_sessions       INTEGER NOT NULL DEFAULT 0,
            successful_sessions  INTEGER NOT NULL DEFAULT 0,
            last_session_at      TEXT NOT NULL,
            updated_at           TEXT NOT NULL
        )
    """)
    await _try_alter(db,
        "ALTER TABLE procedural_memory ADD COLUMN extraction_context TEXT",
        "procedural_memory.extraction_context")
    await _try_alter(db,
        "ALTER TABLE procedural_memory ADD COLUMN first_mover INTEGER NOT NULL DEFAULT 0",
        "procedural_memory.first_mover")

    # 2026-05-26: Bulk-resolve legacy ego-generated follow-ups.
    # Follow-up creation was disabled for ego on 2026-05-16 (dispatch.py).
    # The remaining pending ego_judgment items are stale inter-cycle memos
    # that will never be actioned. Resolve them to declutter the dashboard.
    with contextlib.suppress(Exception):
        await db.execute(
            "UPDATE follow_ups SET "
            "  status = 'completed', "
            "  resolution_notes = 'Bulk-resolved: legacy ego-generated "
            "(creation disabled 2026-05-16)', "
            "  completed_at = datetime('now') "
            "WHERE source LIKE '%ego%' "
            "  AND strategy = 'ego_judgment' "
            "  AND status = 'pending' "
            "  AND pinned = 0"
        )

    # Ego proposals: content integrity tracking (content_hash existed in
    # CREATE TABLE but lacked ALTER TABLE migration for existing installs).
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN content_hash TEXT",
        "ego_proposals.content_hash")
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN original_content TEXT",
        "ego_proposals.original_content")
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN content_size INTEGER",
        "ego_proposals.content_size")

    # Post-dispatch verification: structured expected-outputs metadata
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN expected_outputs TEXT",
        "ego_proposals.expected_outputs")

    # PR-4 (ego proposal-lifecycle redesign, dark schema): revision +
    # revalidation tracking. Added on the base path here (every boot) AND by
    # numbered migration 0071 (PRAGMA-guarded) so the migration ledger is never
    # marked applied with the columns still absent (0071 also runs standalone
    # via `python -m genesis.db.migrations`, without this base path). Both are
    # idempotent: _try_alter suppresses duplicate-column, 0071 skips on PRAGMA —
    # whichever runs first, the other no-ops (no double-add crash).
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN revision_num INTEGER DEFAULT 1",
        "ego_proposals.revision_num")
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN revalidate_at TEXT",
        "ego_proposals.revalidate_at")
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN last_validated_at TEXT",
        "ego_proposals.last_validated_at")

    # Scope stamp (operate|develop): base path + numbered migration 0078,
    # same dual-idempotent pattern as the PR-4 columns above.
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN scope TEXT",
        "ego_proposals.scope")
    await _try_alter(db,
        "ALTER TABLE ego_proposals ADD COLUMN scope_revision INTEGER",
        "ego_proposals.scope_revision")
    await _try_alter(db,
        "ALTER TABLE ego_proposal_revisions ADD COLUMN scope TEXT",
        "ego_proposal_revisions.scope")

    # surplus_tasks.not_before — existed in CREATE TABLE DDL but lacked
    # ALTER TABLE migration for installs created before the column was added.
    await _try_alter(db,
        "ALTER TABLE surplus_tasks ADD COLUMN not_before TEXT",
        "surplus_tasks.not_before")

    # Bulk-resolve stale conversation_pivot observations (>7 days).
    # These are transient topic-shift signals with no downstream consumer.
    # Marks resolved, never deletes — audit trail preserved.
    # Uses Python-computed ISO timestamps to match the T-separator format
    # stored by _record_pivot_observation (datetime('now') uses spaces).
    try:
        from datetime import UTC, datetime
        from datetime import timedelta as _td
        _now = datetime.now(UTC)
        _cutoff = (_now - _td(days=7)).isoformat()
        _now_iso = _now.isoformat()
        cursor = await db.execute(
            "UPDATE observations SET resolved = 1,"
            " resolved_at = ?,"
            " resolution_notes = 'auto-resolved: conversation_pivot TTL (7d) bulk migration'"
            " WHERE type = 'conversation_pivot' AND resolved = 0"
            " AND created_at < ?",
            (_now_iso, _cutoff),
        )
        if cursor.rowcount:
            await db.commit()
            logger.info(
                "Bulk-resolved %d stale conversation_pivot observations",
                cursor.rowcount,
            )
    except Exception:
        logger.debug("conversation_pivot bulk-resolve skipped", exc_info=True)

    # Measurement batch: prompt_hash on eval_events for prompt versioning
    await _try_alter(db,
        "ALTER TABLE eval_events ADD COLUMN prompt_hash TEXT",
        "eval_events.prompt_hash")

    # B2: per-subsystem quality grades (IF NOT EXISTS handles idempotency)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS eval_subsystem_grades (
            id           TEXT PRIMARY KEY,
            period_start TEXT NOT NULL,
            period_end   TEXT NOT NULL,
            period_type  TEXT NOT NULL
                         CHECK (period_type IN ('daily', 'weekly')),
            subsystem    TEXT NOT NULL
                         CHECK (subsystem IN (
                             'memory', 'ego', 'procedural', 'awareness', 'reflection'
                         )),
            grade        TEXT,
            score        REAL,
            factors_json TEXT NOT NULL,
            sample_count INTEGER NOT NULL,
            created_at   TEXT NOT NULL
                         DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_eval_subsystem_grades_period "
        "ON eval_subsystem_grades(subsystem, period_end)"
    )

    # Dream cycle entity resolution audit trail (Sprint 2)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS entity_resolution_audit (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id          TEXT NOT NULL,
            action          TEXT NOT NULL
                            CHECK (action IN (
                                'auto_merge', 'llm_merge', 'contradiction',
                                'succeeded_by', 'flagged', 'skipped'
                            )),
            memory_id_a     TEXT NOT NULL,
            memory_id_b     TEXT NOT NULL,
            content_a       TEXT,
            content_b       TEXT,
            cosine_score    REAL,
            llm_verdict     TEXT,
            llm_reasoning   TEXT,
            survivor_id     TEXT,
            created_at      TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_er_audit_run "
        "ON entity_resolution_audit(run_id)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_er_audit_action "
        "ON entity_resolution_audit(action, created_at)"
    )

    # Pre-computed betweenness centrality cache (Sprint 2)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS centrality_cache (
            memory_id        TEXT PRIMARY KEY,
            centrality_score REAL NOT NULL,
            computed_at      TEXT NOT NULL
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_centrality_score "
        "ON centrality_cache(centrality_score DESC)"
    )

    # Goal decomposition (PR 7): goal_type + cadence_days on user_goals.
    # goal_type distinguishes milestone (achievable) vs continuous (ongoing).
    # cadence_days overrides the global staleness threshold per-goal.
    await _try_alter(
        db,
        "ALTER TABLE user_goals ADD COLUMN goal_type TEXT NOT NULL "
        "DEFAULT 'milestone' CHECK (goal_type IN ('milestone', 'continuous'))",
        "user_goals.goal_type",
    )
    await _try_alter(
        db,
        "ALTER TABLE user_goals ADD COLUMN cadence_days INTEGER",
        "user_goals.cadence_days",
    )

    # Verified Autonomy L8: hash chain columns for tamper-evident audit trails.
    # ego_cycles: chain links ego cycle decisions
    await _try_alter(
        db,
        "ALTER TABLE ego_cycles ADD COLUMN previous_hash TEXT",
        "ego_cycles.previous_hash",
    )
    await _try_alter(
        db,
        "ALTER TABLE ego_cycles ADD COLUMN chain_hash TEXT",
        "ego_cycles.chain_hash",
    )
    # approval_requests: chain links approval decisions
    await _try_alter(
        db,
        "ALTER TABLE approval_requests ADD COLUMN content_hash TEXT",
        "approval_requests.content_hash",
    )
    await _try_alter(
        db,
        "ALTER TABLE approval_requests ADD COLUMN previous_hash TEXT",
        "approval_requests.previous_hash",
    )
    await _try_alter(
        db,
        "ALTER TABLE approval_requests ADD COLUMN chain_hash TEXT",
        "approval_requests.chain_hash",
    )

    # ego_directives: kind='decision' rows (durable user rulings) — see
    # 0066_ego_directive_decisions.py. These MUST be added here (the base
    # create_all_tables path) and not only in the numbered migration, because
    # create_all_tables builds INDEXES (incl. idx_ego_directives_kind_status,
    # which references `kind`) immediately after this function — on an existing
    # DB the CREATE TABLE is a no-op, so without this the index build hits
    # 'no such column: kind'. schema_both_build_paths.
    await _try_alter(
        db,
        "ALTER TABLE ego_directives ADD COLUMN kind TEXT NOT NULL DEFAULT 'directive' "
        "CHECK (kind IN ('directive', 'decision'))",
        "ego_directives.kind",
    )
    await _try_alter(
        db,
        "ALTER TABLE ego_directives ADD COLUMN source_proposal_id TEXT",
        "ego_directives.source_proposal_id",
    )
    await _try_alter(
        db,
        "ALTER TABLE ego_directives ADD COLUMN reaffirm_count INTEGER NOT NULL DEFAULT 0",
        "ego_directives.reaffirm_count",
    )
    await _try_alter(
        db,
        "ALTER TABLE ego_directives ADD COLUMN last_reaffirmed_at TEXT",
        "ego_directives.last_reaffirmed_at",
    )

    # Voice graduation W0 (2026-07-18): provenance/trust columns for graduated
    # overheard content. GROUNDWORK(voice-graduation-w2) — written by the W2
    # policy drainer, dark until then. Mirrored in migration 0068 for the
    # standalone runner; added here too so an existing DB gets them on the
    # base create_all_tables path (schema_both_build_paths).
    await _try_alter(
        db,
        "ALTER TABLE memory_metadata ADD COLUMN provenance_class TEXT",
        "memory_metadata.provenance_class",
    )
    await _try_alter(
        db,
        "ALTER TABLE memory_metadata ADD COLUMN trust_level TEXT",
        "memory_metadata.trust_level",
    )
    await _try_alter(
        db,
        "ALTER TABLE memory_metadata ADD COLUMN attribution TEXT",
        "memory_metadata.attribution",
    )
    await _try_alter(
        db,
        "ALTER TABLE memory_metadata ADD COLUMN origin_ref TEXT",
        "memory_metadata.origin_ref",
    )
    await _try_alter(
        db,
        "ALTER TABLE memory_metadata ADD COLUMN capture_clarity REAL",
        "memory_metadata.capture_clarity",
    )

    # The two stamps the peer-line topic recency comparison needs. Neither
    # table had a timestamp meaning what the comparison requires:
    # session_charters.updated_at is a ROW timestamp (set_pointers and the
    # upsert bump it too), and cc_sessions.last_extracted_at is a PASS
    # watermark the extraction job advances even when it writes no topic
    # (measured: 219/899 live rows carry a watermark with no topic). Mirrored
    # in migration 0091 for the standalone runner; added here so an existing DB
    # gets them on the base create_all_tables path (schema_both_build_paths).
    await _try_alter(
        db,
        "ALTER TABLE session_charters ADD COLUMN mission_updated_at TEXT",
        "session_charters.mission_updated_at",
    )
    await _try_alter(
        db,
        "ALTER TABLE cc_sessions ADD COLUMN topic_updated_at TEXT",
        "cc_sessions.topic_updated_at",
    )

    # Dedup key for the Stop-hook Edit/Write outcome scanner (#1597). Mirrored
    # in migration 0092 for the standalone runner; added here so an existing DB
    # gets the column on the base create_all_tables path BEFORE the unique index
    # idx_tco_tool_use_id is built (INDEXES runs before numbered migrations —
    # schema_both_build_paths / the #1123/#1127 bootstrap-crash class).
    await _try_alter(
        db,
        "ALTER TABLE tool_call_outcomes ADD COLUMN tool_use_id TEXT",
        "tool_call_outcomes.tool_use_id",
    )
    # Class of each failed call and the writer's insert time (#4722). Mirrored
    # in migration 20261115161928_tco_error_class_recorded_at for the runner.
    for _col in ("error_class", "recorded_at"):
        await _try_alter(
            db,
            f"ALTER TABLE tool_call_outcomes ADD COLUMN {_col} TEXT",
            f"tool_call_outcomes.{_col}",
        )

    # Mirror migration 20261231172328 on the create_all_tables upgrade path.
    await _try_alter(
        db, "ALTER TABLE cc_sessions ADD COLUMN client TEXT", "cc_sessions.client",
    )

    # How a session ENDED (crud.cc_sessions.update_status). Mirrored in
    # migration 20261104144136 for the standalone runner; here so an existing DB
    # gets them on the base create_all_tables path (schema_both_build_paths).
    for _col in ("outcome", "outcome_reason", "outcome_paged_at"):
        await _try_alter(
            db,
            f"ALTER TABLE cc_sessions ADD COLUMN {_col} TEXT",
            f"cc_sessions.{_col}",
        )

    # The last tool entry the lesson builder has judged (#4807). Mirrored in
    # migration 20261116040450_cc_sessions_lesson_built_through for the runner.
    await _try_alter(
        db,
        "ALTER TABLE cc_sessions ADD COLUMN lesson_built_through TEXT",
        "cc_sessions.lesson_built_through",
    )

    # The judge-prompt and charter/ledger hashes in the done-marker's rejudge
    # key. Mirrored in migration 20261202200205_resume_marks_judge_keys.
    await _try_alter(
        db,
        "ALTER TABLE resume_marks ADD COLUMN prompt_hash TEXT",
        "resume_marks.prompt_hash",
    )
    await _try_alter(
        db,
        "ALTER TABLE resume_marks ADD COLUMN context_hash TEXT",
        "resume_marks.context_hash",
    )

    # Which labelled client a credentials lookup came from. Mirrored in
    # migration 20261108071709 for the standalone runner (schema_both_build_paths).
    await _try_alter(
        db,
        "ALTER TABLE credential_access_log ADD COLUMN client TEXT",
        "credential_access_log.client",
    )


async def _migrate_cognitive_state_check(db: aiosqlite.Connection) -> None:
    """Rebuild cognitive_state if CHECK constraint lacks 'resilience_degradation'.

    SQLite doesn't support ALTER CHECK — must rebuild the table.
    Idempotent: skips if the constraint already includes the new section.
    """
    try:
        cursor = await db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='cognitive_state'"
        )
        row = await cursor.fetchone()
        if not row or "resilience_degradation" in (row[0] or ""):
            return  # Already up to date or table missing (fresh install handles it)

        # Clean up orphaned temp table from a prior failed attempt
        await db.execute("DROP TABLE IF EXISTS cognitive_state_new")

        await db.execute("""
            CREATE TABLE cognitive_state_new (
                id           TEXT PRIMARY KEY,
                content      TEXT NOT NULL,
                section      TEXT NOT NULL CHECK (section IN (
                    'active_context', 'pending_actions', 'state_flags',
                    'resilience_degradation'
                )),
                generated_by TEXT,
                created_at   TEXT NOT NULL,
                expires_at   TEXT
            )
        """)
        # Only copy rows with valid section values (prevents CHECK violation
        # from aborting the migration if a bug wrote an unexpected value)
        await db.execute("""
            INSERT INTO cognitive_state_new
                (id, content, section, generated_by, created_at, expires_at)
            SELECT id, content, section, generated_by, created_at, expires_at
            FROM cognitive_state
            WHERE section IN ('active_context', 'pending_actions', 'state_flags',
                              'resilience_degradation')
        """)
        await db.execute("DROP TABLE cognitive_state")
        await db.execute("ALTER TABLE cognitive_state_new RENAME TO cognitive_state")
        await db.commit()
        logger.info("cognitive_state table rebuilt with resilience_degradation section")
    except Exception:
        # Attempt cleanup on failure to prevent orphaned temp table
        with contextlib.suppress(Exception):
            await db.execute("DROP TABLE IF EXISTS cognitive_state_new")
        logger.error("cognitive_state CHECK constraint migration failed", exc_info=True)


async def _migrate_ego_proposals_status_check(db: aiosqlite.Connection) -> None:
    """Rebuild ego_proposals if CHECK constraint lacks 'tabled'/'withdrawn'.

    SQLite doesn't support ALTER CHECK — must rebuild the table.
    Idempotent: skips if the constraint already includes the new statuses.

    Does NOT recreate indexes: its sole caller (create_all_tables via
    _migrate_add_columns) runs the module-level INDEXES pass immediately after,
    re-applying all 8 idx_ego_proposals_*. Do not call this standalone in a
    context that needs indexes present.

    LOAD-BEARING ORDER: this runs on the base path BEFORE the numbered-migration
    runner, so it flips the CHECK first and the numbered ego_proposals rebuilds
    (0007/0012) early-return as no-ops. Those numbered migrations still carry
    frozen, column-incomplete copy lists; do NOT remove or reorder this base-path
    rebuild after them, or they could fire on a legacy DB and drop columns
    (locked by test_rebuild_column_preservation.py
    ::test_numbered_ego_rebuilds_stay_inert_on_current_db).
    """
    try:
        cursor = await db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='ego_proposals'"
        )
        row = await cursor.fetchone()
        if not row:
            return  # Table doesn't exist yet (fresh install)
        ddl = row[0] or ""
        if "'tabled'" in ddl and "'withdrawn'" in ddl:
            return  # Already up to date

        await db.execute("DROP TABLE IF EXISTS ego_proposals_rebuild")
        # The rebuild target MUST mirror the canonical ego_proposals CREATE in
        # _tables.py exactly (same columns/types/defaults), differing only by the
        # corrected status CHECK — that parity is asserted by the Unit-D
        # base-vs-rebuild schema test. The row copy below is a runtime
        # column-name intersection (_intersection_copy), NOT a frozen hardcoded
        # list, so a column added to the live table after this CREATE was written
        # can never be silently dropped (a drift canary logs any this lacks).
        await db.execute("""
            CREATE TABLE ego_proposals_rebuild (
                id              TEXT PRIMARY KEY,
                action_type     TEXT NOT NULL,
                action_category TEXT NOT NULL DEFAULT '',
                content         TEXT NOT NULL,
                rationale       TEXT NOT NULL DEFAULT '',
                confidence      REAL NOT NULL DEFAULT 0.0,
                urgency         TEXT NOT NULL DEFAULT 'normal'
                    CHECK (urgency IN ('low', 'normal', 'high', 'critical')),
                alternatives    TEXT NOT NULL DEFAULT '',
                status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'approved', 'rejected',
                                      'expired', 'executed', 'failed',
                                      'tabled', 'withdrawn')),
                user_response   TEXT,
                cycle_id        TEXT,
                batch_id        TEXT,
                created_at      TEXT NOT NULL,
                resolved_at     TEXT,
                expires_at      TEXT,
                rank            INTEGER,
                execution_plan  TEXT,
                recurring       INTEGER DEFAULT 0,
                memory_basis    TEXT DEFAULT '',
                realist_verdict  TEXT,
                realist_reasoning TEXT,
                ego_source       TEXT,
                goal_id          TEXT,
                content_hash     TEXT,
                content_size     INTEGER,
                original_content TEXT,
                expected_outputs TEXT,
                revision_num      INTEGER DEFAULT 1,
                revalidate_at     TEXT,
                last_validated_at TEXT,
                scope             TEXT,
                scope_revision    INTEGER
            )
        """)
        await _intersection_copy(db, src="ego_proposals", dst="ego_proposals_rebuild")
        await db.execute("DROP TABLE ego_proposals")
        await db.execute(
            "ALTER TABLE ego_proposals_rebuild RENAME TO ego_proposals"
        )
        # Indexes are (re)created by create_all_tables' trailing INDEXES pass —
        # this migration's sole caller runs it right after _migrate_add_columns,
        # and all 8 idx_ego_proposals_* live in the module-level INDEXES list —
        # so no inline recreation is needed here.
        await db.commit()
        logger.info("ego_proposals table rebuilt with 'tabled'/'withdrawn' statuses")
    except Exception:
        with contextlib.suppress(Exception):
            await db.execute("DROP TABLE IF EXISTS ego_proposals_rebuild")
        logger.error("ego_proposals CHECK constraint migration failed", exc_info=True)


# The data migration that records the memory_metadata backfill as no longer
# needed on this install (db/data_migrations/d20261229000718_*).
_BACKFILL_SETTLED_ID = "d20261229000718"


async def _memory_metadata_backfill_settled(db: aiosqlite.Connection) -> bool:
    """True once the backfill's data migration has completed on this install.

    Any failure to read the ledger returns False, so the boot runs the backfill
    check as it always did.
    """
    try:
        cursor = await db.execute(
            "SELECT status FROM data_migrations WHERE id = ?", (_BACKFILL_SETTLED_ID,)
        )
        row = await cursor.fetchone()
    except Exception:
        logger.warning("memory_metadata backfill: ledger read failed, running it", exc_info=True)
        return False
    return row is not None and row[0] == "completed"


async def _migrate_backfill_memory_metadata(db: aiosqlite.Connection) -> None:
    """Backfill memory_metadata for memories that predate the table.

    Data sources (in priority order):
    1. Qdrant point payload — has created_at, confidence, known collection
    2. pending_embeddings — has created_at for FTS5-only memories
    3. Epoch fallback — for memories with no Qdrant point or pending record

    Idempotent: uses INSERT OR IGNORE on memory_id PRIMARY KEY.
    Resilient: skips gracefully if Qdrant is unreachable.
    """
    # Check if backfill is needed
    try:
        cursor = await db.execute("SELECT COUNT(*) FROM memory_metadata")
        meta_count = (await cursor.fetchone())[0]
        cursor = await db.execute("SELECT COUNT(*) FROM memory_fts")
        fts_count = (await cursor.fetchone())[0]
        if meta_count >= fts_count or fts_count == 0:
            return  # Already backfilled or nothing to backfill
    except Exception:
        logger.warning("memory_metadata backfill: count check failed, skipping", exc_info=True)
        return

    # Get all FTS5 memory_ids that lack metadata
    try:
        cursor = await db.execute("""
            SELECT f.memory_id, f.collection
            FROM memory_fts f
            LEFT JOIN memory_metadata m ON f.memory_id = m.memory_id
            WHERE m.memory_id IS NULL
        """)
        missing = await cursor.fetchall()
    except Exception:
        logger.warning("memory_metadata backfill: missing-row query failed, skipping", exc_info=True)
        return

    if not missing:
        return

    # Try Qdrant for timestamps + confidence (best source)
    qdrant_data: dict[str, dict] = {}
    try:
        from genesis.qdrant.collections import get_client, scroll_points

        client = get_client()
        for coll in ("episodic_memory", "knowledge_base"):
            offset = None
            while True:
                points, offset = scroll_points(
                    client, collection=coll, limit=500, offset=offset,
                )
                for p in points:
                    qdrant_data[p["id"]] = {
                        "created_at": p["payload"].get(
                            "created_at", "1970-01-01T00:00:00+00:00"
                        ),
                        "confidence": p["payload"].get("confidence"),
                        "collection": coll,
                    }
                if offset is None:
                    break
    except Exception:
        logger.warning(
            "memory_metadata backfill: Qdrant unavailable, using fallback timestamps",
            exc_info=True,
        )

    # Pending embeddings fallback timestamps
    pending_ts: dict[str, str] = {}
    try:
        cursor = await db.execute("SELECT memory_id, created_at FROM pending_embeddings")
        for row in await cursor.fetchall():
            pending_ts[row[0]] = row[1]
    except Exception:
        logger.debug("pending_embeddings lookup skipped (table may not exist yet)", exc_info=True)

    # Insert metadata rows
    inserted = 0
    for memory_id, fts_collection in missing:
        if memory_id in qdrant_data:
            d = qdrant_data[memory_id]
            created_at = d["created_at"]
            collection = d["collection"]
            confidence = d["confidence"]
            status = "embedded"
        elif memory_id in pending_ts:
            created_at = pending_ts[memory_id]
            collection = fts_collection or "episodic_memory"
            confidence = None
            status = "pending"
        else:
            created_at = "1970-01-01T00:00:00+00:00"
            collection = fts_collection or "episodic_memory"
            confidence = None
            status = "fts5_only"

        await db.execute(
            "INSERT OR IGNORE INTO memory_metadata "
            "(memory_id, created_at, collection, confidence, embedding_status) "
            "VALUES (?, ?, ?, ?, ?)",
            (memory_id, created_at, collection, confidence, status),
        )
        inserted += 1

    await db.commit()
    logger.info(
        "Backfilled %d memory_metadata rows (%d from Qdrant, %d from pending, %d epoch fallback)",
        inserted,
        sum(1 for mid, _ in missing if mid in qdrant_data),
        sum(1 for mid, _ in missing if mid not in qdrant_data and mid in pending_ts),
        sum(1 for mid, _ in missing if mid not in qdrant_data and mid not in pending_ts),
    )


async def _migrate_world_model_tables(db: aiosqlite.Connection) -> None:
    """Create user_goals and user_contacts tables for the ego world model.

    Idempotent: CREATE TABLE IF NOT EXISTS.
    """
    from genesis.db.schema._tables import TABLES

    for table_name in ("user_goals", "user_contacts", "ego_directives"):
        ddl = TABLES.get(table_name)
        if ddl:
            try:
                await db.execute(ddl)
            except Exception as exc:
                msg = str(exc).lower()
                if "already exists" not in msg:
                    logger.error(
                        "Failed to create %s: %s", table_name, exc,
                        exc_info=True,
                    )
    await db.commit()


async def seed_data(db: aiosqlite.Connection) -> None:
    """Insert initial seed data (signal weights, drive weights)."""
    await db.executemany(
        """INSERT OR IGNORE INTO signal_weights
           (signal_name, source_mcp, current_weight, initial_weight,
            min_weight, max_weight, feeds_depths)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        SIGNAL_WEIGHTS_SEED,
    )
    # Migrate existing rows from "agent_zero" → "genesis" source (AZ decoupling)
    await db.execute(
        """UPDATE signal_weights SET source_mcp = 'genesis'
           WHERE source_mcp = 'agent_zero'
           AND signal_name IN ('conversations_since_reflection', 'task_completion_quality')""",
    )
    await db.executemany(
        """INSERT OR IGNORE INTO drive_weights
           (drive_name, current_weight, initial_weight, min_weight, max_weight)
           VALUES (?, ?, ?, ?, ?)""",
        DRIVE_WEIGHTS_SEED,
    )
    await db.executemany(
        """INSERT OR IGNORE INTO depth_thresholds
           (depth_name, threshold, floor_seconds, ceiling_count, ceiling_window_seconds)
           VALUES (?, ?, ?, ?, ?)""",
        DEPTH_THRESHOLDS_SEED,
    )
    await db.executemany(
        """INSERT OR IGNORE INTO budgets
           (id, budget_type, limit_usd, warning_pct, active, created_at, updated_at)
           VALUES (?, ?, ?, ?, 1, ?, ?)""",
        BUDGET_SEED,
    )
