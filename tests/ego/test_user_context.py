"""Tests for genesis.ego.user_context — UserEgoContextBuilder."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from freezegun import freeze_time

from genesis.db.schema import TABLES
from genesis.ego.user_context import UserEgoContextBuilder


@pytest.fixture(autouse=True)
def _force_reconcile_off(monkeypatch):
    """These tests predate the PR-5 reconcile lever and assert the board-visible
    (mode=off) rendering of the proposal sections. The blind-drafting default
    (shadow) is covered separately in test_blind_drafting.py."""
    monkeypatch.setattr("genesis.ego.reconcile_config.effective_mode", lambda: "off")


@pytest.fixture
async def db():
    """In-memory DB with tables needed by UserEgoContextBuilder."""
    async with aiosqlite.connect(":memory:") as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("""
            CREATE TABLE user_model_cache (
                id              TEXT PRIMARY KEY DEFAULT 'current',
                person_id       TEXT,
                model_json      TEXT NOT NULL,
                version         INTEGER NOT NULL DEFAULT 1,
                synthesized_at  TEXT NOT NULL,
                synthesized_by  TEXT NOT NULL,
                evidence_count  INTEGER NOT NULL DEFAULT 0,
                last_change_type TEXT,
                last_changed_at TEXT
            )
        """)
        await conn.execute("""
            CREATE TABLE cc_sessions (
                id               TEXT PRIMARY KEY,
                session_type     TEXT NOT NULL,
                user_id          TEXT,
                channel          TEXT,
                model            TEXT NOT NULL,
                effort           TEXT NOT NULL DEFAULT 'medium',
                status           TEXT NOT NULL DEFAULT 'active',
                pid              INTEGER,
                started_at       TEXT NOT NULL,
                last_activity_at TEXT NOT NULL,
                checkpointed_at  TEXT,
                completed_at     TEXT,
                source_tag       TEXT NOT NULL DEFAULT 'foreground',
                metadata         TEXT,
                cc_session_id    TEXT,
                thread_id        TEXT,
                topic            TEXT DEFAULT ''
            )
        """)
        await conn.execute("""
            CREATE TABLE observations (
                id               TEXT PRIMARY KEY,
                person_id        TEXT,
                source           TEXT NOT NULL,
                type             TEXT NOT NULL,
                category         TEXT,
                content          TEXT NOT NULL,
                priority         TEXT NOT NULL,
                speculative      INTEGER NOT NULL DEFAULT 0,
                retrieved_count  INTEGER NOT NULL DEFAULT 0,
                influenced_action INTEGER NOT NULL DEFAULT 0,
                resolved         INTEGER NOT NULL DEFAULT 0,
                resolved_at      TEXT,
                resolution_notes TEXT,
                created_at       TEXT NOT NULL,
                expires_at       TEXT,
                content_hash     TEXT
            )
        """)
        await conn.execute("""
            CREATE TABLE ego_proposals (
                id              TEXT PRIMARY KEY,
                action_type     TEXT NOT NULL,
                action_category TEXT NOT NULL DEFAULT '',
                content         TEXT NOT NULL,
                rationale       TEXT NOT NULL DEFAULT '',
                confidence      REAL NOT NULL DEFAULT 0.0,
                urgency         TEXT NOT NULL DEFAULT 'normal',
                alternatives    TEXT NOT NULL DEFAULT '',
                status          TEXT NOT NULL DEFAULT 'pending',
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
                original_content TEXT,
                content_size     INTEGER,
                expected_outputs TEXT
            )
        """)
        await conn.execute("""
            CREATE TABLE cost_events (
                id               TEXT PRIMARY KEY,
                event_type       TEXT NOT NULL,
                model            TEXT,
                provider         TEXT,
                engine           TEXT,
                task_id          TEXT,
                person_id        TEXT,
                input_tokens     INTEGER,
                output_tokens    INTEGER,
                cost_usd         REAL NOT NULL DEFAULT 0.0,
                metadata         TEXT,
                created_at       TEXT NOT NULL
            )
        """)
        await conn.execute("""
            CREATE TABLE inbox_items (
                id             TEXT PRIMARY KEY,
                file_path      TEXT NOT NULL,
                content_hash   TEXT NOT NULL,
                status         TEXT NOT NULL DEFAULT 'pending',
                batch_id       TEXT,
                response_path  TEXT,
                created_at     TEXT NOT NULL,
                processed_at   TEXT,
                error_message  TEXT,
                retry_count    INTEGER NOT NULL DEFAULT 0,
                evaluated_content TEXT
            )
        """)
        await conn.execute("""
            CREATE TABLE awareness_ticks (
                id              TEXT PRIMARY KEY,
                signals_json    TEXT,
                scores_json     TEXT,
                classified_depth TEXT,
                trigger_reason  TEXT,
                created_at      TEXT NOT NULL
            )
        """)
        await conn.execute("""
            CREATE TABLE follow_ups (
                id               TEXT PRIMARY KEY,
                source           TEXT NOT NULL,
                source_session   TEXT,
                content          TEXT NOT NULL,
                reason           TEXT,
                strategy         TEXT NOT NULL,
                scheduled_at     TEXT,
                status           TEXT NOT NULL DEFAULT 'pending',
                linked_task_id   TEXT,
                priority         TEXT NOT NULL DEFAULT 'medium',
                created_at       TEXT NOT NULL,
                completed_at     TEXT,
                resolution_notes TEXT,
                blocked_reason   TEXT,
                escalated_to     TEXT,
                kind             TEXT NOT NULL DEFAULT 'follow_up',
                domain           TEXT,
                goal_id          TEXT
            )
        """)
        yield conn


@pytest.fixture
def mock_health_data():
    """Mock HealthDataService with realistic snapshot."""
    hd = AsyncMock()
    hd.snapshot.return_value = {
        "timestamp": "2026-04-24T10:00:00+00:00",
        "infrastructure": {
            "genesis.db": {"status": "healthy", "latency_ms": 0.5},
            "qdrant": {"status": "healthy", "latency_ms": 12.3},
            "ollama": {"status": "healthy", "latency_ms": 80.0},
        },
        "resilience": "healthy",
        "queues": {},
        "surplus": {},
        "conversation": {
            "status": "idle",
            "last_user_message_age_s": 600.0,
            "recent_user_turns": 5,
            "recent_assistant_turns": 4,
        },
        "cost": {"daily_total": 0.50},
    }
    return hd


@pytest.fixture
def capabilities():
    return {
        "db": "SQLite database",
        "router": "LLM routing with circuit breakers",
        "memory": "Hybrid memory store",
        "ego": "Autonomous decision-making session",
    }


class TestUserEgoContextBuilder:
    @pytest.mark.asyncio
    async def test_build_produces_markdown(self, db, mock_health_data, capabilities):
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert isinstance(result, str)
        assert "# USER_EGO_CONTEXT" in result
        assert "What Does the User Need?" in result

    # ── User Model ──────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_user_model_section(self, db, mock_health_data, capabilities):
        model_data = json.dumps({
            "active_projects": ["Genesis v3", "Career module"],
            "professional_role": "AI engineer",
            "interests": ["autonomy", "AGI"],
        })
        await db.execute(
            "INSERT INTO user_model_cache "
            "(id, model_json, version, synthesized_at, synthesized_by, evidence_count) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("current", model_data, 3, "2026-04-24T09:00:00", "reflection", 42),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "## User Profile" in result
        assert "v3" in result
        assert "42 evidence points" in result
        assert "active_projects" in result
        assert "Genesis v3" in result
        assert "professional_role" in result
        assert "AI engineer" in result

    @pytest.mark.asyncio
    async def test_user_model_empty(self, db, mock_health_data, capabilities):
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "No user model synthesized yet" in result

    @pytest.mark.asyncio
    async def test_user_model_empty_json(self, db, mock_health_data, capabilities):
        """Model row exists but model_json is empty dict."""
        await db.execute(
            "INSERT INTO user_model_cache "
            "(id, model_json, version, synthesized_at, synthesized_by, evidence_count) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("current", "{}", 1, "2026-04-24T09:00:00", "reflection", 0),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "Model data empty" in result

    # ── Recent Conversations ────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_recent_conversations_section(self, db, mock_health_data, capabilities):
        await db.execute(
            "INSERT INTO cc_sessions "
            "(id, session_type, model, started_at, last_activity_at, source_tag, topic) "
            "VALUES (?, ?, ?, datetime('now'), datetime('now'), ?, ?)",
            ("s1", "foreground", "opus-4", "foreground", "Debug ego dispatch"),
        )
        await db.execute(
            "INSERT INTO cc_sessions "
            "(id, session_type, model, started_at, last_activity_at, source_tag, topic) "
            "VALUES (?, ?, ?, datetime('now', '-1 hour'), datetime('now', '-1 hour'), ?, ?)",
            ("s2", "foreground", "sonnet-4", "foreground", "Review browser stealth"),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "## Recent Conversations" in result
        assert "Debug ego dispatch" in result
        assert "Review browser stealth" in result
        assert "2 sessions" in result

    @pytest.mark.asyncio
    async def test_recent_conversations_empty(self, db, mock_health_data, capabilities):
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "No foreground sessions in last 48h" in result

    @pytest.mark.asyncio
    async def test_recent_conversations_excludes_background(
        self, db, mock_health_data, capabilities,
    ):
        """Background sessions should not appear (source_tag != foreground)."""
        await db.execute(
            "INSERT INTO cc_sessions "
            "(id, session_type, model, started_at, last_activity_at, source_tag, topic) "
            "VALUES (?, ?, ?, datetime('now'), datetime('now'), ?, ?)",
            ("s3", "background_reflection", "sonnet-4", "background", "Nightly reflection"),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "Nightly reflection" not in result

    # ── User-World Observations ─────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_world_snapshot_with_signals(self, db, mock_health_data, capabilities):
        """World snapshot surfaces user-world observation signals."""
        await db.execute(
            "INSERT INTO observations "
            "(id, source, type, category, content, priority, resolved, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
            ("obs1", "recon", "finding", "email_recon", "New job posting at Acme", "high", 0),
        )
        await db.execute(
            "INSERT INTO observations "
            "(id, source, type, category, content, priority, resolved, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
            ("obs2", "inbox", "user_signal", "inbox", "User received project update", "medium", 0),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "User's World" in result
        assert "New job posting at Acme" in result
        assert "User received project update" in result

    @pytest.mark.asyncio
    async def test_world_snapshot_excludes_non_signal_types(
        self, db, mock_health_data, capabilities,
    ):
        """World snapshot only surfaces user_signal/finding/interaction_theme types."""
        await db.execute(
            "INSERT INTO observations "
            "(id, source, type, category, content, priority, resolved, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
            ("obs3", "sentinel", "awareness_tick", "routine", "Health check passed", "low", 0),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "Health check passed" not in result

    @pytest.mark.asyncio
    async def test_world_snapshot_empty(self, db, mock_health_data, capabilities):
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "No world model data yet" in result or "User's World" in result

    @pytest.mark.asyncio
    async def test_resolved_observations_excluded(self, db, mock_health_data, capabilities):
        """Resolved observations should not appear."""
        await db.execute(
            "INSERT INTO observations "
            "(id, source, type, category, content, priority, resolved, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
            ("obs5", "recon", "finding", "email_recon", "Old resolved item", "high", 1),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "Old resolved item" not in result

    # ── Escalations ─────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_escalations_section(self, db, mock_health_data, capabilities):
        await db.execute(
            "INSERT INTO observations "
            "(id, source, type, category, content, priority, resolved, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
            (
                "esc1", "genesis_ego", "escalation_to_user_ego", "outreach",
                "Outreach pipeline down — scheduled messages not sending", "high", 0,
            ),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "Genesis Ego Escalations" in result
        assert "Outreach pipeline down" in result
        assert "[high]" in result

    @pytest.mark.asyncio
    async def test_escalations_record_read_receipt(
        self, db, mock_health_data, capabilities,
    ):
        """Building user-ego context increments retrieved_count on escalations (B2)."""
        await db.execute(
            "INSERT INTO observations "
            "(id, source, type, category, content, priority, resolved, "
            " retrieved_count, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))",
            (
                "esc_rr", "genesis_ego", "escalation_to_user_ego", "outreach",
                "Outreach pipeline needs your decision", "high", 0, 0,
            ),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        await builder.build()
        cur = await db.execute(
            "SELECT retrieved_count FROM observations WHERE id = 'esc_rr'"
        )
        assert (await cur.fetchone())[0] == 1

    @pytest.mark.asyncio
    async def test_escalations_infra_filtered(self, db, mock_health_data, capabilities):
        """Pure infrastructure escalations are filtered from user ego context."""
        await db.execute(
            "INSERT INTO observations "
            "(id, source, type, category, content, priority, resolved, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
            (
                "esc_infra", "genesis_ego", "escalation_to_user_ego", "infrastructure",
                "Qdrant backup failed twice — needs user decision", "high", 0,
            ),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "Qdrant backup failed twice" not in result
        assert "No escalations from Genesis ego" in result

    @pytest.mark.asyncio
    async def test_escalations_infra_filtered_still_recorded_as_read(
        self, db, mock_health_data, capabilities,
    ):
        """A filtered escalation still gets a read-receipt.

        It was selected (and so held a LIMIT slot), but never receipted, so
        retrieved_count stayed 0 and it sorted unread-first forever. The
        receipt records that the row was read this cycle even though its
        text is hidden from the user ego.
        """
        with freeze_time("2026-06-15T12:00:00Z"):
            now = datetime.now(UTC)
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, "
                " retrieved_count, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "esc_infra_rr", "genesis_ego", "escalation_to_user_ego", "infrastructure",
                    "Heartbeat stale for the awareness loop", "high", 0, 0,
                    now.isoformat(),
                ),
            )
            builder = UserEgoContextBuilder(
                db=db, health_data=mock_health_data, capabilities=capabilities,
            )
            await builder.build()
        cur = await db.execute(
            "SELECT retrieved_count FROM observations WHERE id = 'esc_infra_rr'"
        )
        assert (await cur.fetchone())[0] == 1

    @pytest.mark.asyncio
    async def test_escalations_mark_older_same_source_as_possibly_superseded(
        self, db, mock_health_data, capabilities,
    ):
        """An older escalation listed above a newer same-source/category one is flagged.

        The older row is 'high' and the newer one 'medium', so priority order
        puts the older claim first. Without a marker the reader cannot tell a
        newer correction exists.
        """
        with freeze_time("2026-06-15T12:00:00Z"):
            now = datetime.now(UTC)
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "esc_old", "genesis_ego", "escalation_to_user_ego", "outreach",
                    "Root cause demonstrated: the outreach scheduler is dead", "high", 0,
                    (now - timedelta(hours=40)).isoformat(),
                ),
            )
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "esc_new", "genesis_ego", "escalation_to_user_ego", "outreach",
                    "Correction: cause is not demonstrated, only a hypothesis", "medium", 0,
                    (now - timedelta(hours=1)).isoformat(),
                ),
            )
            builder = UserEgoContextBuilder(
                db=db, health_data=mock_health_data, capabilities=capabilities,
            )
            result = await builder.build()

        assert "Root cause demonstrated" in result
        assert "Correction: cause is not demonstrated" in result
        # Ages are hour-granular so the 40h/1h gap is visible.
        assert "[40h ago]" in result
        assert "[1h ago]" in result
        old_line = next(line for line in result.splitlines() if "Root cause demonstrated" in line)
        new_line = next(line for line in result.splitlines() if "Correction: cause" in line)
        assert "possibly superseded" in old_line
        assert "possibly superseded" not in new_line

    @pytest.mark.asyncio
    async def test_escalations_same_source_different_category_not_flagged(
        self, db, mock_health_data, capabilities,
    ):
        """A newer escalation from the same source in a different category must
        not flag an unrelated older escalation as possibly superseded."""
        with freeze_time("2026-06-15T12:00:00Z"):
            now = datetime.now(UTC)
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "esc_cat_old", "genesis_ego", "escalation_to_user_ego", "outreach",
                    "Outreach scheduler stalled on channel A", "high", 0,
                    (now - timedelta(hours=20)).isoformat(),
                ),
            )
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "esc_cat_new", "genesis_ego", "escalation_to_user_ego", "dispatch",
                    "Dispatch worker queue depth grew", "medium", 0,
                    (now - timedelta(hours=1)).isoformat(),
                ),
            )
            builder = UserEgoContextBuilder(
                db=db, health_data=mock_health_data, capabilities=capabilities,
            )
            result = await builder.build()

        old_line = next(line for line in result.splitlines() if "Outreach scheduler stalled" in line)
        new_line = next(line for line in result.splitlines() if "Dispatch worker queue" in line)
        assert "possibly superseded" not in old_line
        assert "possibly superseded" not in new_line

    @pytest.mark.asyncio
    async def test_escalations_generic_category_not_flagged_or_retained(
        self, db, mock_health_data, capabilities,
    ):
        """Production-shaped genesis_ego/escalation rows carry ages without
        supersession notes or peer retention past the LIMIT 10 display cap."""
        with freeze_time("2026-06-15T12:00:00Z"):
            now = datetime.now(UTC)
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "esc_gen_old", "genesis_ego", "escalation_to_user_ego", "escalation",
                    "Unrelated outreach quota alert", "high", 0,
                    (now - timedelta(hours=20)).isoformat(),
                ),
            )
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "esc_gen_new", "genesis_ego", "escalation_to_user_ego", "escalation",
                    "Unrelated billing webhook latency notice", "medium", 0,
                    (now - timedelta(hours=1)).isoformat(),
                ),
            )
            builder = UserEgoContextBuilder(
                db=db, health_data=mock_health_data, capabilities=capabilities,
            )
            result = await builder.build()

        old_line = next(line for line in result.splitlines() if "Unrelated outreach quota" in line)
        new_line = next(line for line in result.splitlines() if "Unrelated billing webhook" in line)
        assert "[20h ago]" in old_line
        assert "[1h ago]" in new_line
        assert "possibly superseded" not in old_line
        assert "possibly superseded" not in new_line

    @pytest.mark.asyncio
    async def test_escalations_generic_category_stays_at_limit_ten(
        self, db, mock_health_data, capabilities,
    ):
        """Ten high genesis_ego/escalation rows plus a newer one stay at 10 entries."""
        with freeze_time("2026-06-15T12:00:00Z"):
            now = datetime.now(UTC)
            for i in range(10):
                await db.execute(
                    "INSERT INTO observations "
                    "(id, source, type, category, content, priority, resolved, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        f"esc_gen_high_{i}", "genesis_ego",
                        "escalation_to_user_ego", "escalation",
                        f"Production escalation item {i}", "high", 0,
                        (now - timedelta(hours=30 - i)).isoformat(),
                    ),
                )
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "esc_gen_eleventh", "genesis_ego", "escalation_to_user_ego", "escalation",
                    "Newer eleventh generic escalation", "medium", 0,
                    (now - timedelta(hours=1)).isoformat(),
                ),
            )
            builder = UserEgoContextBuilder(
                db=db, health_data=mock_health_data, capabilities=capabilities,
            )
            result = await builder.build()

        assert "**10 escalations**" in result
        assert "Newer eleventh generic escalation" not in result
        assert "possibly superseded" not in result

    @pytest.mark.asyncio
    async def test_escalations_newer_correction_retained_past_display_limit(
        self, db, mock_health_data, capabilities,
    ):
        """A newer medium correction is retained past the LIMIT 10 selection.

        Ten high-priority rows fill the primary display selection, with the
        older same-source claim as the tenth. The newer medium correction
        sorts eleventh, so judging supersession only among the primary ten
        would show the older claim unflagged and hide the correction.
        """
        with freeze_time("2026-06-15T12:00:00Z"):
            now = datetime.now(UTC)
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "esc_limit_old", "genesis_ego", "escalation_to_user_ego", "outreach",
                    "Older claim at the display limit boundary", "high", 0,
                    (now - timedelta(hours=40)).isoformat(),
                ),
            )
            for i in range(9):
                await db.execute(
                    "INSERT INTO observations "
                    "(id, source, type, category, content, priority, resolved, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        f"esc_limit_high_{i}", f"other_{i}",
                        "escalation_to_user_ego", "outreach",
                        f"Unrelated high escalation {i}", "high", 0,
                        (now - timedelta(hours=30 - i)).isoformat(),
                    ),
                )
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "esc_limit_new", "genesis_ego", "escalation_to_user_ego", "outreach",
                    "Correction at the limit boundary: the older claim is withdrawn",
                    "medium", 0,
                    (now - timedelta(hours=1)).isoformat(),
                ),
            )
            builder = UserEgoContextBuilder(
                db=db, health_data=mock_health_data, capabilities=capabilities,
            )
            result = await builder.build()

        assert "**11 escalations**" in result
        assert "Older claim at the display limit boundary" in result
        assert "Correction at the limit boundary" in result
        old_line = next(
            line for line in result.splitlines()
            if "Older claim at the display limit" in line
        )
        new_line = next(
            line for line in result.splitlines()
            if "Correction at the limit boundary" in line
        )
        assert "possibly superseded" in old_line
        assert "possibly superseded" not in new_line
        # The retained peer was displayed, so it records a read-receipt too.
        cur = await db.execute(
            "SELECT retrieved_count FROM observations WHERE id = 'esc_limit_new'"
        )
        assert (await cur.fetchone())[0] == 1

    @pytest.mark.asyncio
    async def test_escalations_no_supersession_mark_across_sources(
        self, db, mock_health_data, capabilities,
    ):
        """A newer escalation from a DIFFERENT source does not mark an older one."""
        with freeze_time("2026-06-15T12:00:00Z"):
            now = datetime.now(UTC)
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "esc_a", "genesis_ego", "escalation_to_user_ego", "outreach",
                    "Outreach queue is backing up", "high", 0,
                    (now - timedelta(hours=30)).isoformat(),
                ),
            )
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "esc_b", "sentinel", "escalation_to_user_ego", "security",
                    "Unrelated security review pending", "medium", 0,
                    (now - timedelta(hours=1)).isoformat(),
                ),
            )
            builder = UserEgoContextBuilder(
                db=db, health_data=mock_health_data, capabilities=capabilities,
            )
            result = await builder.build()
        assert "Outreach queue is backing up" in result
        assert "possibly superseded" not in result

    @pytest.mark.asyncio
    async def test_escalations_single_source_no_mark(
        self, db, mock_health_data, capabilities,
    ):
        """A lone escalation from a source is never marked."""
        with freeze_time("2026-06-15T12:00:00Z"):
            now = datetime.now(UTC)
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "esc_lone", "genesis_ego", "escalation_to_user_ego", "outreach",
                    "One open outreach issue", "high", 0,
                    now.isoformat(),
                ),
            )
            builder = UserEgoContextBuilder(
                db=db, health_data=mock_health_data, capabilities=capabilities,
            )
            result = await builder.build()
        assert "One open outreach issue" in result
        assert "possibly superseded" not in result

    @pytest.mark.asyncio
    async def test_escalations_empty(self, db, mock_health_data, capabilities):
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "No escalations from Genesis ego" in result

    # ── Capabilities ────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_capabilities_section(self, db, mock_health_data, capabilities):
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "## Genesis Capabilities" in result
        assert "**db**" in result
        assert "**router**" in result
        assert "**memory**" in result
        assert "**ego**" in result

    @pytest.mark.asyncio
    async def test_capabilities_empty(self, db, mock_health_data):
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities={},
        )
        result = await builder.build()
        assert "No capabilities registered" in result

    # ── System Status (removed from user ego) ─────────────────────────

    @pytest.mark.asyncio
    async def test_no_system_status_section(self, db, mock_health_data, capabilities):
        """System status is intentionally excluded from user ego context.

        User ego has no jurisdiction over Genesis health — system issues
        reach it only via genesis ego escalations.
        """
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "## System Status" not in result

    # ── Output Contract ─────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_output_contract_section(self, db, mock_health_data, capabilities):
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "Output Contract" in result
        assert "proposals" in result
        assert "focus_summary" in result
        assert "JSON" in result
        # The morning report is produced by its own pipeline (D1) — the
        # contract must not instruct a morning_report field.
        assert "morning_report" not in result

    # ── Integration ─────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_all_sections_present(self, db, mock_health_data, capabilities):
        """Verify all expected section headers appear in the output."""
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        expected_sections = [
            "## User Profile",
            "## User Activity Pulse",
            "## Recent Conversations",
            "## User Goals",
            "## User's World",
            "## Backlogs",
            "## Genesis Ego Escalations",
            "## Genesis Capabilities",
            "## Open Threads",
            "## Active Proposals",
            "## Recurring Patterns (72h)",
            "## Goal Progress (7d)",
            "## Output Contract",
        ]
        for section in expected_sections:
            assert section in result, f"Missing section: {section}"

    @pytest.mark.asyncio
    async def test_user_goals_renders_id(self, db, mock_health_data, capabilities):
        """Goal IDs should appear in the rendered goals section."""
        await db.execute(TABLES["user_goals"])
        await db.execute(
            "INSERT INTO user_goals "
            "(id, title, category, priority, status, confidence, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))",
            ("goal-abc-123", "Land AI engineering role", "career", "high", "active", 0.8),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "id=goal-abc-123" in result
        assert "Land AI engineering role" in result

    @pytest.mark.asyncio
    async def test_goal_progress_with_executed_proposals(
        self, db, mock_health_data, capabilities,
    ):
        """Goal progress section shows executed proposals grouped by goal."""
        await db.execute(TABLES["user_goals"])
        await db.execute(
            "INSERT INTO user_goals "
            "(id, title, category, priority, status, confidence, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))",
            ("goal-xyz", "Ship Genesis v4", "project", "high", "active", 0.7),
        )
        await db.execute(
            "INSERT INTO ego_proposals "
            "(id, action_type, content, status, goal_id, "
            " user_response, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, datetime('now'))",
            ("prop-1", "investigate", "Research v4 architecture",
             "executed", "goal-xyz", "session:abc12345|completed:Research done"),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "## Goal Progress" in result
        assert "Ship Genesis v4" in result
        assert "Research v4 architecture" in result
        assert "id=goal-xyz" in result

    @pytest.mark.asyncio
    async def test_goal_progress_empty(self, db, mock_health_data, capabilities):
        """Goal progress section renders gracefully when no data."""
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "## Goal Progress" in result

    @pytest.mark.asyncio
    async def test_user_model_long_value_truncated(
        self, db, mock_health_data, capabilities,
    ):
        """Long model field values are truncated to 300 chars."""
        long_val = "X" * 500
        model_data = json.dumps({"active_projects": long_val})
        await db.execute(
            "INSERT INTO user_model_cache "
            "(id, model_json, version, synthesized_at, synthesized_by, evidence_count) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("current", model_data, 1, "2026-04-24T09:00:00", "reflection", 1),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "..." in result
        assert "X" * 500 not in result

    @pytest.mark.asyncio
    async def test_observation_priority_ordering(self, db, mock_health_data, capabilities):
        """Higher priority observations should appear before lower."""
        await db.execute(
            "INSERT INTO observations "
            "(id, source, type, category, content, priority, resolved, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
            ("obs_lo", "recon", "finding", "email_recon", "LOW_ITEM", "low", 0),
        )
        await db.execute(
            "INSERT INTO observations "
            "(id, source, type, category, content, priority, resolved, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
            ("obs_hi", "recon", "finding", "email_recon", "CRITICAL_ITEM", "critical", 0),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        crit_pos = result.index("CRITICAL_ITEM")
        low_pos = result.index("LOW_ITEM")
        assert crit_pos < low_pos, "Critical items should appear before low-priority items"

    # ── User Activity Pulse (3a) ───────────────────────────────────────

    @pytest.mark.asyncio
    async def test_activity_pulse_with_signals(self, db, mock_health_data, capabilities):
        """Non-zero user-facing signals are surfaced as prose."""
        signals = json.dumps([
            {"name": "user_goal_staleness", "value": 0.5, "source": "follow_ups+user_model"},
            {"name": "user_session_pattern", "value": 0.8, "source": "cc_sessions"},
            {"name": "conversations_since_reflection", "value": 3.0, "source": "cc_sessions"},
            {"name": "software_error_spike", "value": 0.1, "source": "circuit_breakers"},
        ])
        await db.execute(
            "INSERT INTO awareness_ticks "
            "(id, signals_json, classified_depth, created_at) "
            "VALUES (?, ?, ?, datetime('now'))",
            ("tick1", signals, "Micro", ),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "## User Activity Pulse" in result
        # User-facing signals present
        assert "User Goal Staleness" in result
        assert "moderately stale" in result
        assert "User Session Pattern" in result
        assert "deviates significantly" in result
        assert "Conversations Since Reflection" in result
        # Genesis-internal signal excluded
        assert "Software Error Spike" not in result
        assert "circuit_breakers" not in result

    @pytest.mark.asyncio
    async def test_activity_pulse_baseline_note_rendered(
        self, db, mock_health_data, capabilities,
    ):
        """A persisted baseline_note is appended as ground truth, and the
        interpretation text stays direction-neutral on a surge."""
        signals = json.dumps([
            {
                "name": "user_session_pattern", "value": 0.8,
                "source": "cc_sessions",
                # A SURGE: recent far above baseline
                "baseline_note": (
                    "Baseline: 4.0 sessions/day (last 21d). "
                    "Recent: 27.0/day (last 3d). 0.0=typical, 1.0=very unusual."
                ),
            },
        ])
        await db.execute(
            "INSERT INTO awareness_ticks "
            "(id, signals_json, classified_depth, created_at) "
            "VALUES (?, ?, ?, datetime('now'))",
            ("tick_note", signals, "Micro", ),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "deviates significantly" in result
        assert "Baseline: 4.0 sessions/day" in result
        assert "Recent: 27.0/day" in result
        # The old inverted reading must be gone
        assert "below their baseline" not in result

    @pytest.mark.asyncio
    async def test_activity_pulse_old_tick_without_note(
        self, db, mock_health_data, capabilities,
    ):
        """Ticks persisted before baseline_note existed degrade gracefully
        to the neutral interpretation with no note appended."""
        signals = json.dumps([
            {"name": "user_session_pattern", "value": 0.8, "source": "cc_sessions"},
        ])
        await db.execute(
            "INSERT INTO awareness_ticks "
            "(id, signals_json, classified_depth, created_at) "
            "VALUES (?, ?, ?, datetime('now'))",
            ("tick_old", signals, "Micro", ),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "deviates significantly" in result
        assert "Baseline:" not in result

    @pytest.mark.asyncio
    async def test_activity_pulse_all_zero(self, db, mock_health_data, capabilities):
        """All user-facing signals at 0.0 → nominal message."""
        signals = json.dumps([
            {"name": "user_goal_staleness", "value": 0.0, "source": "follow_ups"},
            {"name": "user_session_pattern", "value": 0.0, "source": "cc_sessions"},
        ])
        await db.execute(
            "INSERT INTO awareness_ticks "
            "(id, signals_json, classified_depth, created_at) "
            "VALUES (?, ?, ?, datetime('now'))",
            ("tick2", signals, "Micro", ),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "All user activity signals nominal" in result

    @pytest.mark.asyncio
    async def test_activity_pulse_no_ticks(self, db, mock_health_data, capabilities):
        """No awareness ticks recorded → graceful fallback."""
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "No awareness ticks recorded" in result

    @pytest.mark.asyncio
    async def test_activity_pulse_dict_format(self, db, mock_health_data, capabilities):
        """signals_json stored as dict (legacy format) still works."""
        signals = json.dumps({
            "user_goal_staleness": {"name": "user_goal_staleness", "value": 0.9, "source": "follow_ups"},
        })
        await db.execute(
            "INSERT INTO awareness_ticks "
            "(id, signals_json, classified_depth, created_at) "
            "VALUES (?, ?, ?, datetime('now'))",
            ("tick3", signals, "Micro", ),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "User Goal Staleness" in result
        assert "significantly stale" in result

    # ── Model Freshness Warning (3d) ───────────────────────────────────

    @pytest.mark.asyncio
    async def test_model_freshness_warning_shown(self, db, mock_health_data, capabilities):
        """Stale model + recent activity → warning shown."""
        # Model synthesized 5 days ago
        old_date = (datetime.now(UTC) - timedelta(days=5)).isoformat()
        model_data = json.dumps({"active_projects": ["Genesis v3"]})
        await db.execute(
            "INSERT INTO user_model_cache "
            "(id, model_json, version, synthesized_at, synthesized_by, evidence_count) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("current", model_data, 3, old_date, "reflection", 42),
        )
        # 5 foreground sessions since synthesis
        for i in range(5):
            await db.execute(
                "INSERT INTO cc_sessions "
                "(id, session_type, model, started_at, last_activity_at, source_tag, topic) "
                "VALUES (?, ?, ?, datetime('now'), datetime('now'), ?, ?)",
                (f"s{i}", "foreground", "opus-4", "foreground", f"Session {i}"),
            )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "Model may be stale" in result
        assert "5d old" in result
        assert "5 conversations since" in result

    @pytest.mark.asyncio
    async def test_model_freshness_no_warning_when_fresh(
        self, db, mock_health_data, capabilities,
    ):
        """Recent model → no warning."""
        model_data = json.dumps({"active_projects": ["Genesis v3"]})
        await db.execute(
            "INSERT INTO user_model_cache "
            "(id, model_json, version, synthesized_at, synthesized_by, evidence_count) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("current", model_data, 3, datetime.now(UTC).isoformat(), "reflection", 42),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "Model may be stale" not in result

    @pytest.mark.asyncio
    async def test_model_freshness_no_warning_few_sessions(
        self, db, mock_health_data, capabilities,
    ):
        """Old model but few sessions since → no warning (not enough signal)."""
        old_date = (datetime.now(UTC) - timedelta(days=10)).isoformat()
        model_data = json.dumps({"active_projects": ["Genesis v3"]})
        await db.execute(
            "INSERT INTO user_model_cache "
            "(id, model_json, version, synthesized_at, synthesized_by, evidence_count) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("current", model_data, 3, old_date, "reflection", 42),
        )
        # Only 1 session since (below threshold of 3)
        await db.execute(
            "INSERT INTO cc_sessions "
            "(id, session_type, model, started_at, last_activity_at, source_tag, topic) "
            "VALUES (?, ?, ?, datetime('now'), datetime('now'), ?, ?)",
            ("s1", "foreground", "opus-4", "foreground", "One session"),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "Model may be stale" not in result

    # ── Backlog Summary (3c) ──────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_backlog_with_items(self, db, mock_health_data, capabilities):
        """Backlogs section shows counts and oldest ages."""
        old_date = (datetime.now(UTC) - timedelta(days=6)).isoformat()
        await db.execute(
            "INSERT INTO inbox_items "
            "(id, file_path, content_hash, status, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("i1", "/inbox/test.md", "abc", "pending", old_date),
        )
        await db.execute(
            "INSERT INTO inbox_items "
            "(id, file_path, content_hash, status, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("i2", "/inbox/test2.md", "def", "processing", datetime.now(UTC).isoformat()),
        )
        # Terminal rows are not backlog — a superseded row (replaced by a
        # newer snapshot) must not inflate the count or its oldest age.
        very_old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
        for rid, status in (("i3", "superseded"), ("i4", "failed"), ("i5", "completed")):
            await db.execute(
                "INSERT INTO inbox_items "
                "(id, file_path, content_hash, status, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (rid, f"/inbox/{rid}.md", "ghi", status, very_old),
            )
        await db.execute(
            "INSERT INTO observations "
            "(id, source, type, category, content, priority, resolved, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("f1", "recon", "finding", "finding", "Interesting article", "medium", 0, old_date),
        )
        # A genuine user_world item — counts toward "Awaiting user input".
        await db.execute(
            "INSERT INTO follow_ups "
            "(id, source, content, strategy, status, priority, domain, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("fu1", "ego", "Review draft", "user_input_needed", "pending",
             "high", "user_world", old_date),
        )
        # An internal item under the SAME strategy must NOT inflate the user
        # backlog — PR3 scopes the "Awaiting user input" counter to user_world.
        await db.execute(
            "INSERT INTO follow_ups "
            "(id, source, content, strategy, status, priority, domain, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("fu2", "foreground_session", "Fix internal bug", "user_input_needed",
             "pending", "high", "internal", old_date),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "## Backlogs" in result
        assert "**Inbox**: 2 pending" in result
        assert "6d ago" in result
        assert "**Recon findings**: 1 pending" in result
        # Only the user_world item is counted (internal fu2 excluded).
        assert "**Awaiting user input**: 1 pending" in result

    @pytest.mark.asyncio
    async def test_backlog_all_clear(self, db, mock_health_data, capabilities):
        """Empty backlogs show 'all clear' message."""
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "All backlogs clear" in result

    @pytest.mark.asyncio
    async def test_backlog_excludes_completed(self, db, mock_health_data, capabilities):
        """Completed inbox items don't count."""
        await db.execute(
            "INSERT INTO inbox_items "
            "(id, file_path, content_hash, status, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("i3", "/inbox/done.md", "ghi", "completed", datetime.now(UTC).isoformat()),
        )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder.build()
        assert "All backlogs clear" in result

    # ── Recurring Patterns (72h) ──────────────────────────────────────

    @pytest.mark.asyncio
    async def test_recurring_patterns_detected(self, db, mock_health_data, capabilities):
        """3+ observations of same (type, category) appear as pattern."""
        for i in range(4):
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 0, datetime('now'))",
                (f"pat{i}", "test", "finding", "email_recon",
                 f"Recruiter email #{i}", "medium"),
            )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder._recurring_patterns_section()
        assert "finding/email_recon" in result
        assert "\u00d74" in result

    @pytest.mark.asyncio
    async def test_recurring_patterns_below_threshold(self, db, mock_health_data, capabilities):
        """Fewer than 3 observations do NOT trigger pattern detection."""
        for i in range(2):
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 0, datetime('now'))",
                (f"few{i}", "test", "task_detected", "user_request",
                 f"Task #{i}", "low"),
            )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder._recurring_patterns_section()
        assert "No recurring patterns detected" in result

    @pytest.mark.asyncio
    async def test_recurring_patterns_excludes_resolved(self, db, mock_health_data, capabilities):
        """Resolved observations are excluded from pattern detection."""
        for i in range(4):
            await db.execute(
                "INSERT INTO observations "
                "(id, source, type, category, content, priority, resolved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, datetime('now'))",
                (f"res{i}", "test", "finding", "email_recon",
                 f"Resolved email #{i}", "medium"),
            )
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder._recurring_patterns_section()
        assert "No recurring patterns detected" in result

    # ── Goal Deep Dive ──────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_goal_deep_dive_empty_without_focus_id(
        self, db, mock_health_data, capabilities,
    ):
        """Deep dive returns empty string when no focus_id is set."""
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        await builder.build()
        result = await builder._goal_deep_dive_section()
        assert result == ""

    @pytest.mark.asyncio
    async def test_goal_deep_dive_renders_with_focus_id(
        self, db, mock_health_data, capabilities,
    ):
        """Deep dive renders full goal info when focus_id is set."""
        await db.execute(TABLES["user_goals"])
        await db.execute(
            "INSERT INTO user_goals "
            "(id, title, category, priority, status, description, "
            " timeline, confidence, created_at, updated_at, progress_notes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("goal-dd1", "Master Kubernetes", "learning", "high", "active",
             "Learn K8s for deployment", "2026-06-30", 0.6,
             "2026-05-01", "2026-05-10",
             json.dumps([
                 {"date": "2026-05-05", "note": "Completed pods tutorial"},
                 {"date": "2026-05-10", "note": "Started services chapter"},
             ])),
        )
        await db.commit()

        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        builder._current_focus_id = "goal-dd1"
        result = await builder._goal_deep_dive_section()

        assert "Goal Deep Dive: Master Kubernetes" in result
        assert "goal-dd1" in result
        assert "learning" in result
        assert "high" in result
        assert "2026-06-30" in result
        assert "Completed pods tutorial" in result
        assert "Started services chapter" in result

    @pytest.mark.asyncio
    async def test_goal_deep_dive_shows_proposals(
        self, db, mock_health_data, capabilities,
    ):
        """Deep dive shows linked proposals."""
        await db.execute(TABLES["user_goals"])
        # Fixture creates ego_proposals inline without goal_id — add column
        import contextlib
        with contextlib.suppress(Exception):
            await db.execute(
                "ALTER TABLE ego_proposals ADD COLUMN goal_id TEXT",
            )
        await db.execute(
            "INSERT INTO user_goals "
            "(id, title, category, priority, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("goal-dd2", "Fix Auth", "project", "critical", "active",
             "2026-05-01", "2026-05-10"),
        )
        await db.execute(
            "INSERT INTO ego_proposals "
            "(id, action_type, content, status, goal_id, confidence, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("prop-1", "investigate", "Audit auth middleware",
             "executed", "goal-dd2", 0.9, "2026-05-12"),
        )
        await db.commit()

        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        builder._current_focus_id = "goal-dd2"
        result = await builder._goal_deep_dive_section()

        assert "Goal-Linked Proposals" in result
        assert "Audit auth middleware" in result
        assert "completed" in result  # NEUTRAL_STATUS maps executed → completed

    @pytest.mark.asyncio
    async def test_goal_deep_dive_stuck_diagnosis(
        self, db, mock_health_data, capabilities,
    ):
        """>= threshold executed proposals on an active goal → stuck diagnosis."""
        import contextlib

        await db.execute(TABLES["user_goals"])
        with contextlib.suppress(Exception):
            await db.execute("ALTER TABLE ego_proposals ADD COLUMN goal_id TEXT")
        await db.execute(
            "INSERT INTO user_goals "
            "(id, title, category, priority, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("goal-stuck", "Ship Feature", "project", "high", "active",
             "2026-05-01", "2026-05-10"),
        )
        for i in range(2):  # GOAL_STUCK_EXECUTED_THRESHOLD
            await db.execute(
                "INSERT INTO ego_proposals "
                "(id, action_type, content, status, goal_id, confidence, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (f"sp-{i}", "investigate", "tried something",
                 "executed", "goal-stuck", 0.8, "2026-05-12"),
            )
        await db.commit()

        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        builder._current_focus_id = "goal-stuck"
        result = await builder._goal_deep_dive_section()

        assert "Stuck Signal" in result
        assert "2 executed proposals" in result
        assert "Diagnose WHY" in result
        # anti-timidity guardrail: must NOT steer the ego to just close it
        assert "avoids the problem" in result

    @pytest.mark.asyncio
    async def test_goal_deep_dive_no_stuck_below_threshold(
        self, db, mock_health_data, capabilities,
    ):
        """< threshold executed proposals → no stuck diagnosis rendered."""
        import contextlib

        await db.execute(TABLES["user_goals"])
        with contextlib.suppress(Exception):
            await db.execute("ALTER TABLE ego_proposals ADD COLUMN goal_id TEXT")
        await db.execute(
            "INSERT INTO user_goals "
            "(id, title, category, priority, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("goal-ok", "On Track", "project", "high", "active",
             "2026-05-01", "2026-05-10"),
        )
        await db.execute(
            "INSERT INTO ego_proposals "
            "(id, action_type, content, status, goal_id, confidence, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("op-0", "investigate", "first attempt",
             "executed", "goal-ok", 0.8, "2026-05-12"),
        )
        await db.commit()

        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        builder._current_focus_id = "goal-ok"
        result = await builder._goal_deep_dive_section()

        assert "Stuck Signal" not in result

    @pytest.mark.asyncio
    async def test_goal_deep_dive_skip_depth(
        self, db, mock_health_data, capabilities,
    ):
        """Deep dive returns empty when depth is 'skip'."""
        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        builder._current_focus_id = "goal-123"
        result = await builder._goal_deep_dive_section(depth="skip")
        assert result == ""

    # ── Goal Hierarchy Rendering ─────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_hierarchy_rendering(self, db, mock_health_data, capabilities):
        """Goals with parent_goal_id render as indented children."""
        await db.execute(TABLES["user_goals"])
        now = "2026-05-30T12:00:00Z"
        # Parent goal
        await db.execute(
            "INSERT INTO user_goals "
            "(id, title, category, priority, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("parent-1", "Build Platform", "project", "high", "active",
             now, now),
        )
        # Child goal
        await db.execute(
            "INSERT INTO user_goals "
            "(id, title, category, priority, status, parent_goal_id, "
            " created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("child-1", "Ship API", "project", "medium", "active",
             "parent-1", now, now),
        )
        await db.commit()

        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        result = await builder._user_goals_section()

        assert "Build Platform" in result
        assert "Ship API" in result
        assert "↳" in result  # Child rendered with indent marker

    @pytest.mark.asyncio
    async def test_deep_dive_shows_subgoals(
        self, db, mock_health_data, capabilities,
    ):
        """Deep dive on a parent shows its subgoals."""
        await db.execute(TABLES["user_goals"])
        now = "2026-05-30T12:00:00Z"
        await db.execute(
            "INSERT INTO user_goals "
            "(id, title, category, priority, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("parent-dd", "Master Plan", "project", "high", "active",
             now, now),
        )
        await db.execute(
            "INSERT INTO user_goals "
            "(id, title, category, priority, status, parent_goal_id, "
            " created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("child-dd", "Phase 1", "project", "medium", "active",
             "parent-dd", now, now),
        )
        await db.commit()

        builder = UserEgoContextBuilder(
            db=db, health_data=mock_health_data, capabilities=capabilities,
        )
        builder._current_focus_id = "parent-dd"
        result = await builder._goal_deep_dive_section()

        assert "Subgoals" in result
        assert "Phase 1" in result
