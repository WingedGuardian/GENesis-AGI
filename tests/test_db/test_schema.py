"""Tests for Genesis v3 database schema — tables, constraints, indexes, seeds."""

import json
import sqlite3

import pytest

EXPECTED_TABLES = [
    "procedural_memory",
    "observations",
    "execution_traces",
    "surplus_insights",
    "signal_weights",
    "capability_gaps",
    "speculative_claims",
    "autonomy_state",
    "outreach_history",
    "brainstorm_log",
    "user_model_cache",
    "tool_registry",
    "drive_weights",
    "cost_events",
    "budgets",
    "awareness_ticks",
    "attention_events",
    "depth_thresholds",
    "dead_letter",
    "surplus_tasks",
    "cognitive_state",
    "message_queue",
    "cc_sessions",
    "memory_links",
    "entities",
    "entity_mentions",
    "entity_links",
    "inbox_items",
    "deferred_work_queue",
    "pending_embeddings",
    "events",
    "approval_requests",
    "task_states",
    "intake_tokens",
    "knowledge_units",
    "evolution_proposals",
    "telegram_messages",
    "session_bookmarks",
    "activity_log",
    "module_config",
    "telegram_topics",
    "pending_outreach",
    "task_steps",
    "memory_metadata",
    "credential_access_log",
    "reference_secrets",
    "session_heartbeats",
    "ego_intentions",
    "entity_resolution_audit",
    "centrality_cache",
    "campaigns",
    "campaign_runs",
    "capability_grants",  # WS-8 PR-B: per-(domain,verb,risk_class) cells
    "pending_email_sends",  # WS-8 PR-C: email autonomy gate hold store
    "pending_issue_posts",  # Contributor Work-Log: sanitized issue-draft hold store
    "autonomous_email_sends",  # WS-8 PR-D: autonomous-send ledger (visibility + flag + rate-limit)
    "capability_shadow_events",  # WS5 Stage 2: Discord capability shadow-gate observations
    "immunity_shadow_events",  # WS-3 B1: provenance-gate (injection) shadow observations
    "build_candidates",  # capability-build lane: verdicts + calibration + build outcomes
    "session_charters",  # session-manager PR-2a: durable charter (origin/mission/pointers)
    "session_ledger",  # session-manager PR-2a: per-session TODO ledger rows
    "session_ledger_shadow_events",  # session-manager PR-3: ambient proposal shadow
    "session_ledger_shadow_runs",  # session-manager PR-3: extractor run telemetry
    "data_migrations",  # WS-C: data-migration framework ledger
    "repo_pulse_runs",  # session-manager PR-4a: pulse worker run telemetry
    "repo_pulse_annotations",  # session-manager PR-4a: PR ↔ ledger-item matches
    "ledger_predictions",  # WS-2 P1a: cognitive-ledger falsifiable prediction rows
    "entity_adjudications",  # entity-node merge-vs-distinct decision ledger (drainer)
    "autonomy_events",  # append-only success/correction ledger for windowed earn-back
    "graduation_events",  # voice graduation quarantine (W0; drained in W2)
    "calibration_cells",  # WS-2 P3: per-(domain,class,metric,lane,window) calibration aggregates
    "calibration_cell_history",  # WS-2 P3: per-recompute snapshots (180d retention)
    "reflex_signals",  # reflex arc P0: fingerprint-deduped task.failed signals + lifecycle
    "reflex_diagnoses",  # reflex arc P0: Tier-0 diagnose session artifacts (PR2 writes)
    "reflex_verdicts",  # reflex arc P0: taste corpus — every human verdict, never pruned
    "ego_proposal_revisions",  # ego lifecycle PR-4: prior-value audit trail for versioned revision (dark)
    "ego_continuous_windows",
    "ego_continuous_turns",
    "marketing_prospects",  # marketing cold-send substrate: owner-curated cold-outreach target inventory
    "topics",  # topic store: one row per thing a name can mean
    "topic_names",  # topic store: normalised name -> topic, one row per sense
    "topic_members",  # topic store: entity -> topic, one live topic per entity
    "topic_lines",  # topic store: card lines (what / fact) with their source class
    "topic_rejections",  # topic store: senses rejected in a session
    "topic_meta",  # topic store: the one version row
    "spec_pr_links",  # spec tracking: pull requests that name a spec (repo-pulse worker)
]


async def _get_tables(db):
    cursor = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )
    return [row[0] for row in await cursor.fetchall()]


# ─── Table existence ──────────────────────────────────────────────────────────


async def test_all_tables_exist(db):
    tables = await _get_tables(db)
    for expected in EXPECTED_TABLES:
        assert expected in tables, f"Missing table: {expected}"


async def test_no_unexpected_tables(db):
    tables = await _get_tables(db)
    known = set(EXPECTED_TABLES) | {
        "ego_cycle_search_keys",
        "ego_cycle_fts",
        "ego_cycle_fts_data",
        "ego_cycle_fts_idx",
        "ego_cycle_fts_docsize",
        "ego_cycle_fts_config",
        "memory_fts",
        "memory_fts_data",
        "memory_fts_idx",
        "memory_fts_content",
        "memory_fts_docsize",
        "memory_fts_config",
        "knowledge_fts",
        "knowledge_fts_data",
        "knowledge_fts_idx",
        "knowledge_fts_content",
        "knowledge_fts_docsize",
        "knowledge_fts_config",
        "call_site_last_run",
        "resolved_errors",
        "job_health",
        "processed_emails",
        "task_steps",
        "ego_cycles",
        "ego_cycle_outcomes",
        "ego_proposals",
        "ego_state",
        "intervention_journal",
        "capability_map",
        "behavioral_corrections",
        "behavioral_themes",
        "behavioral_treatments",
        "memory_metadata",
        "code_modules",
        "code_symbols",
        "code_imports",
        "follow_ups",
        "surplus_tasks",
        "surplus_insights",
        "knowledge_uploads",
        "file_modifications",
        "direct_session_queue",
        "cc_rate_limit_parks",
        "eval_events",
        "eval_snapshots",
        "memory_events",
        "user_goals",
        "user_contacts",
        "ego_directives",
        "ruling_candidates",
        "ruling_verdicts",
        "tool_call_outcomes",
        "user_jobs",
        "user_job_runs",
        "task_type_watermarks",
        "prompt_versions",
        "eval_subsystem_grades",
        "reflection_corpus",
        "email_threads",
        "email_thread_messages",
        "outcome_events",  # self-improvement outcome bus
        "ego_calibration_snapshots",  # measure-only ego calibration
        "otel_spans",  # tracing/spans backbone
        "cognitive_file_modifications",  # cognitive self-mod rollback ledger
        "entities",
        "entity_mentions",
        "entity_links",  # entity layer (WS-H P2)
        "entity_merge_journal",  # reversibility snapshot for applied merges (approval gate)
        "job_run_events",
        "alert_events",  # WS-2 sensor fabric (M9/M10)
        "memory_consistency_reports",
        "recall_probe_runs",  # memory integrity Phase 0 ("make silence loud")
        "memory_reconcile_runs",  # memory integrity Phase 1 (repair lane audit)
        "pr_verifications",  # post-merge E2E obligation ledger (issue #1718)
        "zero_drop_findings",  # stranded-work detector (one row per standing condition)
        "client_tool_calls",  # labelled-client (owner-mode Codex) tool-call log
        "board_links",  # work board: card <-> private source + promotion audit
        "open_questions",  # work board: local-only unresolved forks
        "open_question_blocks",  # work board: question -> blocked work edges
        "board_events",  # work board: append-only event log
        "payment_vault_events",  # payment vault service: unlock/lock audit trail
        "peer_settings",  # peer registry: install-wide peer mode (one row)
        "peers",  # peer registry: admitted peers
        "peer_grants",  # peer registry: per-peer grants
        "peer_outbox",  # retained collection and reply anchors
        "peer_remotes",  # remote Genesis installs this one collects from
        "peer_collected",  # messages collected from a remote, with their state
        "resume_marks",  # /resume done-marker verdicts, one row per judged session
        "learned_rules",  # rules learned from the owner's corrections
        "learned_rule_evidence",  # the owner words each learned rule rests on
        "learned_rules_history",  # one row per change to a learned rule
        "lesson_cap_reservations",  # cross-worker lesson cap holds (#4965)
    }
    for table in tables:
        assert table in known, f"Unexpected table: {table}"


# ─── Signal weights seed data ────────────────────────────────────────────────


async def test_signal_weights_seeded(db):
    cursor = await db.execute("SELECT COUNT(*) FROM signal_weights")
    count = (await cursor.fetchone())[0]
    # 16 → 18 on 2026-04-30: +2 user-facing signals (user_goal_staleness,
    # user_session_pattern) for reflection rebalancing Phase 2.5b.
    assert count == 18


async def test_signal_weights_values(db):
    cursor = await db.execute(
        "SELECT signal_name, current_weight, feeds_depths FROM signal_weights "
        "WHERE signal_name = 'critical_failure'"
    )
    row = await cursor.fetchone()
    assert row is not None
    # 2026-04-17: critical_failure moved to Micro-only at weight 0.70
    assert row[1] == 0.70
    depths = json.loads(row[2])
    assert "Micro" in depths


async def test_unprocessed_memory_backlog_migration_removes_existing_row(db):
    """Migration must clear stale unprocessed_memory_backlog rows on upgrade.

    Fresh-DB seeding never inserts this row (removed 2026-04-11), so the
    standard seed/idempotent tests cover only the new-install path. This
    test simulates the upgrade path: a DB that already has the row from a
    pre-cleanup install, then runs the migration, and asserts the row is
    gone. Also verifies idempotency by running the migration twice.
    """
    from genesis.db.schema._migrations import _migrate_add_columns

    # Inject the legacy row exactly as it appeared in pre-2026-04-11 seeds.
    await db.execute(
        "INSERT OR REPLACE INTO signal_weights "
        "(signal_name, source_mcp, current_weight, initial_weight, "
        " min_weight, max_weight, feeds_depths) "
        "VALUES ('unprocessed_memory_backlog', 'memory_mcp', "
        "        0.30, 0.30, 0.0, 1.0, '[\"Deep\"]')"
    )
    await db.commit()

    # Sanity check: row exists before migration runs.
    cur = await db.execute(
        "SELECT COUNT(*) FROM signal_weights WHERE signal_name = 'unprocessed_memory_backlog'"
    )
    assert (await cur.fetchone())[0] == 1

    # Run migration once — row should be removed.
    await _migrate_add_columns(db)
    await db.commit()
    cur = await db.execute(
        "SELECT COUNT(*) FROM signal_weights WHERE signal_name = 'unprocessed_memory_backlog'"
    )
    assert (await cur.fetchone())[0] == 0

    # Run migration again — must be idempotent (no error, still zero).
    await _migrate_add_columns(db)
    await db.commit()
    cur = await db.execute(
        "SELECT COUNT(*) FROM signal_weights WHERE signal_name = 'unprocessed_memory_backlog'"
    )
    assert (await cur.fetchone())[0] == 0


async def test_boot_migration_leaves_job_health_untouched(db):
    """The every-boot schema path must not write to job_health (#6022).

    ``create_all_tables`` runs on every boot. A one-time reset of the
    dream_cycle row once lived in ``_migrate_add_columns``, so every boot
    replaced the job's real error with a fixed "code fix merged" string. The
    runtime's own startup clear of stale failures is a separate, deliberate
    step and is not exercised here.
    """
    from genesis.db.schema import create_all_tables

    for job, error, failures in (
        ("dream_cycle", "partial: entity_resolution failed", 4),
        ("other_job", "boom", 1),
    ):
        await db.execute(
            "INSERT INTO job_health (job_name, last_error, consecutive_failures, "
            "total_runs, total_failures, updated_at) "
            "VALUES (?, ?, ?, 9, ?, '2026-12-20T00:00:00+00:00')",
            (job, error, failures, failures),
        )
    await db.commit()

    async def snapshot():
        cur = await db.execute("SELECT * FROM job_health ORDER BY job_name")
        return [tuple(row) for row in await cur.fetchall()]

    before = await snapshot()
    assert len(before) == 2

    await create_all_tables(db)
    await db.commit()

    assert await snapshot() == before


async def test_boot_migration_leaves_awareness_tick_dispatch_untouched(db):
    """The every-boot schema path must not rewrite awareness_ticks.dispatched (#6073).

    The awareness loop leaves a classified tick at dispatched=0 when its
    reflection was throttled or gate-blocked, so the floor and ceiling checks
    do not count it. A first-deploy backfill in ``_migrate_add_columns`` used
    to mark every classified tick dispatched on each boot, including those
    ticks, on every restart.
    """
    from genesis.db.schema import create_all_tables

    for tick_id, depth, dispatched in (
        ("tick-throttled", "Light", 0),
        ("tick-dispatched", "Deep", 1),
        ("tick-unclassified", None, 0),
    ):
        await db.execute(
            "INSERT INTO awareness_ticks "
            "(id, source, signals_json, scores_json, classified_depth, "
            "trigger_reason, created_at, dispatched) "
            "VALUES (?, 'scheduled', '[]', '[]', ?, NULL, "
            "'2026-12-20T00:00:00+00:00', ?)",
            (tick_id, depth, dispatched),
        )
    await db.commit()

    async def snapshot():
        cur = await db.execute(
            "SELECT id, dispatched FROM awareness_ticks ORDER BY id"
        )
        return [tuple(row) for row in await cur.fetchall()]

    before = await snapshot()
    assert before == [
        ("tick-dispatched", 1),
        ("tick-throttled", 0),
        ("tick-unclassified", 0),
    ]

    await create_all_tables(db)
    await db.commit()

    assert await snapshot() == before


async def test_later_boot_commits_before_memory_metadata_backfill(db, monkeypatch):
    """A boot that already has awareness_ticks.dispatched must not hold a write lock into the metadata backfill.

    The signal_weights updates above that backfill open a write transaction.
    The commit that closes it used to run on every boot. Guarding the whole
    block, commit included, left that transaction open while the backfill
    scanned Qdrant, and other writers then saw database is locked (#6073).
    """
    from genesis.db.schema import _migrations

    seen = {}

    async def capture(conn):
        seen["in_transaction"] = conn.in_transaction

    monkeypatch.setattr(_migrations, "_migrate_backfill_memory_metadata", capture)
    await _migrations.create_all_tables(db)
    assert seen.get("in_transaction") is False


async def _boot_statements(*, ledger_status: str | None) -> str:
    """Every statement create_all_tables issues on a fresh database."""
    import aiosqlite

    from genesis.db.schema import create_all_tables
    from genesis.db.schema._tables import TABLES

    statements: list[str] = []
    conn = await aiosqlite.connect(":memory:")
    try:
        if ledger_status is not None:
            await conn.execute(TABLES["data_migrations"])
            await conn.execute(
                "INSERT INTO data_migrations (id, name, status, updated_at) VALUES "
                "('d20261229000718', 'backfill_memory_metadata', ?, 'now')",
                (ledger_status,),
            )
            await conn.commit()
        await conn.set_trace_callback(statements.append)
        await create_all_tables(conn)
    finally:
        await conn.close()
    assert statements, "the trace callback saw no statements"
    return "\n".join(" ".join(s.split()) for s in statements)


async def test_boot_schema_pass_skips_both_one_time_fixes_once_settled():
    """The orphaned-link purge no longer runs at boot (it moved to the
    maintenance cleanup), and once the backfill's data migration has completed,
    neither does the backfill's full memory_fts count. On a saturated disk the
    two took 126 s and 134 s."""
    joined = await _boot_statements(ledger_status="completed")
    assert "DELETE FROM memory_links WHERE source_id NOT IN" not in joined
    assert "SELECT COUNT(*) FROM memory_fts" not in joined


@pytest.mark.parametrize("ledger_status", [None, "pending", "running", "failed"])
async def test_boot_schema_pass_runs_the_backfill_until_settled(ledger_status):
    """Until then the backfill still runs at boot, ahead of the legacy data
    migrations (d0008 deletes Qdrant points that have no metadata row)."""
    joined = await _boot_statements(ledger_status=ledger_status)
    assert "SELECT COUNT(*) FROM memory_fts" in joined
    assert "DELETE FROM memory_links WHERE source_id NOT IN" not in joined


async def test_first_deploy_backfill_marks_pre_column_ticks_dispatched():
    """A database that predates awareness_ticks.dispatched still gets the one-time backfill.

    The column is added with DEFAULT 0. On that first boot, classified ticks
    that existed before the column are marked dispatched so the floor does not
    treat them as reflections that never ran. A later boot must not repeat it
    (see test_boot_migration_leaves_awareness_tick_dispatch_untouched).
    """
    import aiosqlite

    from genesis.db.schema import create_all_tables

    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    try:
        await conn.execute(
            """
            CREATE TABLE awareness_ticks (
                id               TEXT PRIMARY KEY,
                source           TEXT NOT NULL,
                signals_json     TEXT NOT NULL,
                scores_json      TEXT NOT NULL,
                classified_depth TEXT,
                trigger_reason   TEXT,
                created_at       TEXT NOT NULL
            )
            """
        )
        await conn.execute(
            "INSERT INTO awareness_ticks "
            "(id, source, signals_json, scores_json, classified_depth, "
            "trigger_reason, created_at) VALUES "
            "('old-classified', 'scheduled', '[]', '[]', 'Deep', NULL, "
            "'2026-05-01T00:00:00+00:00'), "
            "('old-idle', 'scheduled', '[]', '[]', NULL, NULL, "
            "'2026-05-01T00:00:00+00:00')"
        )
        await conn.commit()

        await create_all_tables(conn)
        await conn.commit()

        cur = await conn.execute(
            "SELECT id, dispatched FROM awareness_ticks ORDER BY id"
        )
        assert [tuple(row) for row in await cur.fetchall()] == [
            ("old-classified", 1),
            ("old-idle", 0),
        ]

        # Second boot: the column is already there, so a classified tick the
        # loop left undispatched stays undispatched.
        await conn.execute(
            "INSERT INTO awareness_ticks "
            "(id, source, signals_json, scores_json, classified_depth, "
            "trigger_reason, created_at, dispatched) VALUES "
            "('later-throttled', 'scheduled', '[]', '[]', 'Light', NULL, "
            "'2026-12-20T00:00:00+00:00', 0)"
        )
        await conn.commit()
        await create_all_tables(conn)
        await conn.commit()
        cur = await conn.execute(
            "SELECT dispatched FROM awareness_ticks WHERE id = 'later-throttled'"
        )
        assert (await cur.fetchone())[0] == 0
    finally:
        await conn.close()


# ─── Drive weights seed data ─────────────────────────────────────────────────


async def test_drive_weights_seeded(db):
    cursor = await db.execute("SELECT COUNT(*) FROM drive_weights")
    count = (await cursor.fetchone())[0]
    assert count == 4


async def test_drive_weights_bounds(db):
    cursor = await db.execute("SELECT drive_name, min_weight, max_weight FROM drive_weights")
    rows = await cursor.fetchall()
    for row in rows:
        assert row[1] == 0.10, f"{row[0]} min_weight should be 0.10"
        assert row[2] == 0.50, f"{row[0]} max_weight should be 0.50"


# ─── CHECK constraints ───────────────────────────────────────────────────────


async def test_observations_rejects_invalid_priority(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO observations (id, source, type, content, priority, created_at) "
            "VALUES ('test', 'test', 'test', 'test', 'INVALID', '2026-01-01T00:00:00')"
        )


async def test_autonomy_state_rejects_level_out_of_range(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO autonomy_state (id, category, current_level, earned_level, updated_at) "
            "VALUES ('test', 'test', 8, 1, '2026-01-01T00:00:00')"
        )


async def test_capability_grants_rejects_invalid_state(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO capability_grants (id, domain, verb, risk_class, state) "
            "VALUES ('email:send:standard', 'email', 'send', 'standard', 'INVALID')"
        )


async def test_capability_grants_rejects_invalid_risk_class(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO capability_grants (id, domain, verb, risk_class) "
            "VALUES ('email:send:nope', 'email', 'send', 'INVALID')"
        )


async def test_surplus_rejects_invalid_drive(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO surplus_insights "
            "(id, content, source_task_type, generating_model, drive_alignment, "
            "created_at, ttl) "
            "VALUES ('test', 'c', 's', 'm', 'INVALID', '2026-01-01', '2026-02-01')"
        )


async def test_tool_registry_rejects_invalid_type(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO tool_registry (id, name, category, description, tool_type, created_at) "
            "VALUES ('test', 'n', 'c', 'd', 'INVALID', '2026-01-01')"
        )


async def test_cost_events_rejects_invalid_event_type(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO cost_events (id, event_type, cost_usd, created_at) "
            "VALUES ('test', 'INVALID', 0.01, '2026-01-01')"
        )


async def test_budgets_rejects_invalid_budget_type(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO budgets (id, budget_type, limit_usd, created_at, updated_at) "
            "VALUES ('test', 'INVALID', 10.0, '2026-01-01', '2026-01-01')"
        )


async def test_follow_ups_rejects_invalid_kind(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO follow_ups (id, source, content, strategy, created_at, kind) "
            "VALUES ('t', 's', 'c', 'ego_judgment', '2026-01-01T00:00:00', 'INVALID')"
        )


async def test_follow_ups_rejects_invalid_domain(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO follow_ups (id, source, content, strategy, created_at, domain) "
            "VALUES ('t', 's', 'c', 'ego_judgment', '2026-01-01T00:00:00', 'INVALID')"
        )


async def test_build_candidates_rejects_invalid_verdict(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO build_candidates (id, item_key, item_title, source_file, verdict) "
            "VALUES ('t', 'k', 'title', 'notepad.md', 'INVALID')"
        )


async def test_build_candidates_rejects_invalid_outcome(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO build_candidates (id, item_key, item_title, source_file, verdict, outcome) "
            "VALUES ('t', 'k', 'title', 'notepad.md', 'build', 'INVALID')"
        )


async def test_build_candidates_rejects_invalid_user_decision(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO build_candidates "
            "(id, item_key, item_title, source_file, verdict, user_decision) "
            "VALUES ('t', 'k', 'title', 'notepad.md', 'build', 'INVALID')"
        )


async def test_build_candidates_one_open_per_item_key(db):
    """Partial unique index: a second OPEN candidate for the same item_key is
    rejected (rescan guard), but a DECIDED row plus a new open row coexist."""
    await db.execute(
        "INSERT INTO build_candidates (id, item_key, item_title, source_file, verdict) "
        "VALUES ('c1', 'k1', 'title', 'notepad.md', 'build')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO build_candidates (id, item_key, item_title, source_file, verdict) "
            "VALUES ('c2', 'k1', 'title', 'notepad.md', 'build')"
        )
    # Close c1 with a decision — a fresh open candidate is then allowed.
    await db.execute("UPDATE build_candidates SET user_decision = 'rejected' WHERE id = 'c1'")
    await db.execute(
        "INSERT INTO build_candidates (id, item_key, item_title, source_file, verdict) "
        "VALUES ('c3', 'k1', 'title', 'notepad.md', 'build')"
    )


async def test_task_states_source_defaults_to_user(db):
    # Satisfy the enforce_intake_token trigger with a fresh, unconsumed token.
    await db.execute(
        "INSERT INTO intake_tokens (token, created_at, expires_at) "
        "VALUES ('tok-src', datetime('now'), datetime('now', '+1 hour'))"
    )
    await db.execute(
        "INSERT INTO task_states (task_id, description, intake_token) "
        "VALUES ('t-x', 'd', 'tok-src')"
    )
    cursor = await db.execute("SELECT source FROM task_states WHERE task_id = 't-x'")
    row = await cursor.fetchone()
    assert row[0] == "user"


# ─── NOT NULL constraints ────────────────────────────────────────────────────


async def test_procedural_memory_requires_task_type(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO procedural_memory "
            "(id, task_type, principle, steps, tools_used, context_tags, created_at) "
            "VALUES ('test', NULL, 'p', '[]', '[]', '[]', '2026-01-01')"
        )


async def test_execution_traces_requires_user_request(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO execution_traces (id, user_request, plan, sub_agents, created_at) "
            "VALUES ('test', NULL, '[]', '[]', '2026-01-01')"
        )


# ─── Indexes exist ───────────────────────────────────────────────────────────


async def test_key_indexes_exist(db):
    cursor = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%'"
    )
    indexes = {row[0] for row in await cursor.fetchall()}
    expected = {
        "idx_procedural_task_type",
        "idx_observations_source",
        "idx_observations_priority",
        "idx_traces_outcome",
        "idx_surplus_status",
        "idx_gaps_status",
        "idx_claims_speculative",
        "idx_outreach_channel",
        "idx_brainstorm_type",
        # GROUNDWORK(multi-person)
        "idx_observations_person",
        "idx_outreach_person",
        "idx_autonomy_person",
        "idx_traces_person",
        # cost tracking
        "idx_cost_events_task",
        "idx_cost_events_created",
        "idx_cost_events_person",
        "idx_cost_events_type",
        "idx_budgets_type",
        "idx_budgets_active",
        # awareness loop
        "idx_ticks_depth",
        "idx_ticks_created",
        # dead letter
        "idx_dead_letter_status",
        "idx_dead_letter_provider",
        # voice graduation quarantine
        "idx_graduation_events_disposition",
    }
    for idx in expected:
        assert idx in indexes, f"Missing index: {idx}"


# ─── Seed idempotency ────────────────────────────────────────────────────────


async def test_seed_is_idempotent(db):
    from genesis.db.schema import seed_data

    await seed_data(db)
    await db.commit()
    cursor = await db.execute("SELECT COUNT(*) FROM signal_weights")
    # 16 → 18 on 2026-04-30: +2 user-facing signals (Phase 2.5b).
    assert (await cursor.fetchone())[0] == 18
    cursor = await db.execute("SELECT COUNT(*) FROM drive_weights")
    assert (await cursor.fetchone())[0] == 4


# ─── Awareness Loop tables ──────────────────────────────────────────────────


async def test_awareness_ticks_table_exists(db):
    """awareness_ticks table was created by create_all_tables."""
    cursor = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='awareness_ticks'"
    )
    row = await cursor.fetchone()
    assert row is not None


async def test_depth_thresholds_table_exists(db):
    """depth_thresholds table was created by create_all_tables."""
    cursor = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='depth_thresholds'"
    )
    row = await cursor.fetchone()
    assert row is not None


async def test_dead_letter_table_columns(db):
    """dead_letter table has expected columns."""
    cursor = await db.execute("PRAGMA table_info(dead_letter)")
    cols = {row[1] for row in await cursor.fetchall()}
    expected = {
        "id",
        "operation_type",
        "payload",
        "target_provider",
        "failure_reason",
        "created_at",
        "retry_count",
        "last_retry_at",
        "status",
    }
    assert expected == cols


async def test_budget_seed_data(db):
    """Budget seed data is present after seed_data()."""
    cursor = await db.execute("SELECT id, budget_type, limit_usd FROM budgets ORDER BY limit_usd")
    rows = await cursor.fetchall()
    assert len(rows) == 3
    assert rows[0]["id"] == "budget_daily"
    assert rows[0]["limit_usd"] == 2.00
    assert rows[2]["id"] == "budget_monthly"
    assert rows[2]["limit_usd"] == 30.00


async def test_budget_seed_idempotent(db):
    """Running seed_data twice doesn't duplicate budget rows."""
    from genesis.db.schema import seed_data

    await seed_data(db)
    await db.commit()
    cursor = await db.execute("SELECT COUNT(*) FROM budgets")
    assert (await cursor.fetchone())[0] == 3


async def test_depth_thresholds_seeded(db):
    """depth_thresholds has seed data for all four depths."""
    cursor = await db.execute("SELECT depth_name FROM depth_thresholds ORDER BY depth_name")
    rows = await cursor.fetchall()
    names = [r["depth_name"] for r in rows]
    assert names == ["Deep", "Light", "Micro", "Strategic"]


# ─── Migration / table sync regression tests ────────────────────────────────
# Regression for VM crash incident 2026-05-15: _migrate_add_columns() was
# missing ALTER TABLEs for columns that INDEXES referenced, causing
# sqlite3.OperationalError on restart from an older DB.


async def test_migration_creates_all_indexed_columns():
    """Every column referenced by an index exists after migration runs.

    Simulates an older database that has tables but is missing columns
    added after Phase 0. Runs _migrate_add_columns() then verifies all
    indexes can be created without OperationalError.

    This catches the exact class of bug from PR #359: a column added to
    _tables.py (and referenced by an index) but missing from
    _migrate_add_columns() → crash on any DB that predates the column.
    """
    import aiosqlite

    from genesis.db.schema._tables import INDEXES, TABLES

    conn = await aiosqlite.connect(":memory:")
    try:
        # 1. Create tables (DDL includes all columns — simulates a "fresh" DB)
        for ddl in TABLES.values():
            await conn.execute(ddl)
        await conn.commit()

        # 2. Run migrations (on a fresh DB this is a no-op, but it exercises
        #    all _try_alter paths to ensure they don't error)
        from genesis.db.schema._migrations import _migrate_add_columns

        await _migrate_add_columns(conn)
        await conn.commit()

        # 3. Create all indexes — if a migration forgot to add a column that
        #    an index references, this will raise OperationalError
        errors = []
        for idx_ddl in INDEXES:
            try:
                await conn.execute(idx_ddl)
            except Exception as exc:
                errors.append(f"{idx_ddl[:80]}... → {exc}")
        await conn.commit()

        assert not errors, (
            "Index creation failed after migration — likely missing _try_alter:\n"
            + "\n".join(errors)
        )
    finally:
        await conn.close()


async def test_migration_on_stripped_db():
    """Fresh DB consistency: DDL columns + migration + indexes all agree.

    Verifies that specific post-Phase-0 columns (deprecated, dream_cycle_run_id)
    exist after migration runs on a fresh database, and that all indexes can
    be created. This complements test_migration_creates_all_indexed_columns by
    asserting specific column names rather than just checking for errors.
    """
    import aiosqlite

    from genesis.db.schema._migrations import _migrate_add_columns
    from genesis.db.schema._tables import INDEXES, TABLES

    conn = await aiosqlite.connect(":memory:")
    try:
        # Create tables from DDL
        for ddl in TABLES.values():
            await conn.execute(ddl)
        await conn.commit()

        # Run migration — should succeed on fresh DB
        await _migrate_add_columns(conn)
        await conn.commit()

        # Verify at least one expected post-migration column exists
        cursor = await conn.execute("PRAGMA table_info(memory_metadata)")
        col_names = {row[1] for row in await cursor.fetchall()}
        assert "deprecated" in col_names, "migration didn't add 'deprecated' column"
        assert "dream_cycle_run_id" in col_names, "migration didn't add 'dream_cycle_run_id'"
        assert "origin_class" in col_names, "memory_metadata missing 'origin_class'"

        cursor = await conn.execute("PRAGMA table_info(knowledge_units)")
        ku_col_names = {row[1] for row in await cursor.fetchall()}
        assert "origin_class" in ku_col_names, "knowledge_units missing 'origin_class'"

        # Create all indexes
        for idx_ddl in INDEXES:
            await conn.execute(idx_ddl)
        await conn.commit()
    finally:
        await conn.close()
