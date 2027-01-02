"""User ego context builder — assembles user-focused operational briefing.

The user ego sees the world through the user's eyes: their conversations,
their interests, their pending work, and what Genesis can do for them.
Genesis infrastructure is intentionally excluded — system issues reach
the user ego ONLY via genesis ego escalations.

This is an automated prompt generator — it builds the prompt the user
WOULD give if they were sitting here. The quality of this prompt
determines the quality of the ego's autocomplete.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite

from genesis.awareness.types import USER_FACING_SIGNALS
from genesis.ego.context import ContextReceipts, ContextSections
from genesis.ego.domain_classifier import is_genesis_internal as _is_genesis_internal
from genesis.ego.types import NEUTRAL_STATUS

logger = logging.getLogger(__name__)

# Observation categories that represent user-world signals.
# Used by GenesisEgoContextBuilder to EXCLUDE these from its system-focused view.
_USER_WORLD_CATEGORIES = frozenset(
    {
        "email_recon",
        "inbox",
        "finding",
        "interest",
        "interests",
        "contribution",
        "user_model_delta",
        # User-domain categories — genesis ego should not see these
        "career",
        "career_advancement",
        "career_application",
        "content",
        "content_publishing",
        "content_distribution",
        "goal_management",
        "goal_review",
        "portfolio",
        "marketing",
        "outreach",
        "networking",
    }
)

# Genesis-internal keyword detection now lives in genesis.ego.domain_classifier
# (shared with follow-up domain classification); imported above as
# _is_genesis_internal.


class UserEgoContextBuilder:
    """Builds the user-focused operational briefing for the user ego.

    Current-state only — no historical lookups. The ego uses
    memory_recall on demand for historical context.

    Data sources (ordered by signal value):
    1. User model — who the user is, what they care about
    2. User activity pulse — user-facing awareness signals
    3. Recent conversations — what the user is working on
    4. User-world observations — email, inbox, findings
    5. Genesis ego escalations — things Genesis can't resolve alone
    6. Capabilities — what Genesis CAN do but ISN'T doing
    7. Open threads — pending follow-ups

    NOTE: System health is intentionally EXCLUDED. The user ego has no
    jurisdiction over Genesis infrastructure. System issues reach it ONLY
    via genesis ego escalations (source 5 above).
    """

    def __init__(
        self,
        *,
        db: aiosqlite.Connection,
        health_data: Any | None = None,  # Retained for API compat; unused
        capabilities: dict[str, str] | None = None,
    ) -> None:
        self._db = db
        self._capabilities = capabilities or {}

    async def build(
        self,
        *,
        context_weights: dict[str, str] | None = None,
        focus_id: str | None = None,
    ) -> str:
        return "\n".join(text for _, text in await self.build_sections(
            context_weights=context_weights, focus_id=focus_id, receipts=None,
        ))

    async def build_sections(
        self,
        *,
        context_weights: dict[str, str] | None = None,
        focus_id: str | None = None,
        receipts: ContextReceipts | None,
    ) -> ContextSections:
        """Assemble the full user ego context.

        Parameters
        ----------
        context_weights:
            Per-section weight dict from the focus selector.
            Values: "always", "deep", "light", "skip".
            When None, all sections render at full depth (backward compat).
        focus_id:
            Target ID from the focus selector (e.g., a goal_id for
            goal_review cycles). Used by _goal_deep_dive_section to
            render focused context on a specific goal.
        """
        from genesis.ego.focus import _ALWAYS_SECTIONS

        self._current_focus_id = focus_id
        # Blind drafting (see genesis_context.build): withhold the pending board
        # from drafting context when the reconcile stage is active (shadow/live).
        from genesis.ego import reconcile_config

        self._blind_drafting = reconcile_config.effective_mode() != "off"
        weights = dict(context_weights) if context_weights else {}
        # Primary enforcement is in compaction.assemble_context(). This
        # is a defense-in-depth guard for direct build() callers.
        for section in _ALWAYS_SECTIONS:
            if weights.get(section) in ("skip", "light"):
                weights[section] = "deep"

        sections: ContextSections = [
            ("title", "# USER_EGO_CONTEXT — What Does the User Need?\n"),
            ("identity",
            "*You are Genesis's user-facing intelligence. "
            "This is your user's world. What would they ask you "
            "to do if they were here right now?*\n"),
        ]

        # Map weight keys → section methods. Order matches the original
        # build() order for deterministic output.
        section_map: list[tuple[str, Any]] = [
            ("user_model", self._user_model_section),
            ("intentions", self._intentions_section),
            ("goals", self._user_goals_section),
            ("directives", self._user_directives_section),
            ("settled_decisions", self._settled_decisions_section),
            ("world_snapshot", self._world_snapshot_section),
            ("activity_pulse", self._user_activity_pulse_section),
            ("recent_conversations", self._recent_conversations_section),
            ("backlog_summary", self._backlog_summary_section),
            ("escalations", self._genesis_escalations_section),
            ("capabilities", self._capabilities_section),
            # System status removed — user ego has no jurisdiction over
            # Genesis health. Issues reach it ONLY via escalations.
            ("follow_ups", self._follow_ups_section),
            ("proposal_history", self._proposal_history_section),
            ("proposal_board", self._proposal_board_section),
            ("execution_outcomes", self._execution_outcomes_section),
            ("ego_qa", self._ego_question_section),
            ("goal_progress", self._goal_progress_section),
            ("goal_deep_dive", self._goal_deep_dive_section),
            ("capability_performance", self._capability_performance_section),
            ("recurring_patterns", self._recurring_patterns_section),
            ("output_contract", self._output_contract_section),
        ]

        if self._blind_drafting:
            section_map = [(k, m) for k, m in section_map if k != "proposal_board"]

        import asyncio

        for key, method in section_map:
            depth = weights.get(key, "deep")
            if depth == "skip":
                continue
            is_async = asyncio.iscoroutinefunction(method)
            if key == "escalations" and receipts is not None:
                result = await self._genesis_escalations_section(
                    depth=depth, receipt_ids=receipts.setdefault(key, []),
                )
            elif depth == "light":
                result = await method(depth="light") if is_async else method(depth="light")
            else:
                # "deep" or "always" — full depth (default behavior)
                result = await method() if is_async else method()
            sections.append((key, result))

        return sections

    # -- Section builders --

    async def _user_model_section(self, *, depth: str = "deep") -> str:
        """Who the user is — from user_model_cache."""
        lines = ["## User Profile\n"]

        try:
            cursor = await self._db.execute(
                "SELECT model_json, version, synthesized_at, evidence_count "
                "FROM user_model_cache WHERE id = 'current'"
            )
            row = await cursor.fetchone()
        except Exception:
            logger.error("Failed to query user_model_cache", exc_info=True)
            lines.append("*User model not available.*\n")
            return "\n".join(lines)

        if not row:
            lines.append("*No user model synthesized yet.*\n")
            return "\n".join(lines)

        model_json, version, synthesized_at, evidence_count = row

        if depth == "light":
            return (
                f"## User Profile\n"
                f"*v{version}, {evidence_count} evidence points, "
                f"synthesized {synthesized_at[:10]}*\n"
            )

        lines.append(
            f"*v{version}, {evidence_count} evidence points, "
            f"last synthesized {synthesized_at[:10]}*\n"
        )

        # 3d: Model freshness warning — flag when model is stale
        # relative to recent conversation activity.
        try:
            synth_dt = datetime.fromisoformat(synthesized_at)
            if synth_dt.tzinfo is None:
                synth_dt = synth_dt.replace(tzinfo=UTC)
            age_days = (datetime.now(UTC) - synth_dt).days
            cursor = await self._db.execute(
                "SELECT COUNT(*) FROM cc_sessions "
                "WHERE source_tag = 'foreground' "
                "AND started_at > ?",
                (synthesized_at,),
            )
            freshness_row = await cursor.fetchone()
            sessions_since = freshness_row[0] if freshness_row else 0
            if age_days >= 3 and sessions_since >= 3:
                lines.append(
                    f"**Warning: Model may be stale**: {age_days}d old, "
                    f"{sessions_since} conversations since last synthesis\n"
                )
        except Exception:
            pass  # Non-critical enrichment

        try:
            model = json.loads(model_json) if model_json else {}
        except (json.JSONDecodeError, TypeError):
            model = {}

        if not model:
            lines.append("*Model data empty.*\n")
            return "\n".join(lines)

        # Extract the most actionable fields for ego decision-making
        priority_keys = [
            "active_projects",
            "current_focus",
            "priorities",
            "goals",
            "professional_role",
            "expertise_areas",
            "communication_preferences",
            "autonomy_preferences",
            "decision_making_style",
            "interests",
            "active_investigations",
            "binding_constraints",
            "bottleneck_awareness",
        ]

        for key in priority_keys:
            if key in model:
                val = model[key]
                if isinstance(val, str) and len(val) > 300:
                    val = val[:300] + "..."
                elif isinstance(val, (list, dict)):
                    val = json.dumps(val, default=str)
                    if len(val) > 300:
                        val = val[:300] + "..."
                lines.append(f"- **{key}**: {val}")

        # Count remaining fields the ego can explore via MCP
        shown = len([k for k in priority_keys if k in model])
        remaining = len(model) - shown
        if remaining > 0:
            lines.append(f"\n*{remaining} more fields available via memory_recall.*")

        lines.append("")
        return "\n".join(lines)

    async def _intentions_section(self, *, depth: str = "deep") -> str:
        """Deferred intentions for review.

        depth is accepted for interface consistency but ignored — intentions
        are in _ALWAYS_SECTIONS and always render at full depth.
        """
        from genesis.ego.intentions_context import build_intentions_section

        return await build_intentions_section(self._db, "user_ego_cycle")

    async def _user_goals_section(self, *, depth: str = "deep") -> str:
        """Active user goals — the bedrock of the world model."""
        lines = ["## User Goals\n"]

        try:
            from genesis.db.crud import user_goals

            # origin="user": ego-owned goals must never render as user
            # directives in the user ego's world model.
            goals = await user_goals.list_active(
                self._db,
                limit=20,
                origin="user",
            )
        except Exception:
            logger.debug("Failed to query user goals", exc_info=True)
            lines.append("*Goal tracking not yet populated.*\n")
            return "\n".join(lines)

        if not goals:
            lines.append(
                "*No goals tracked yet. Goals will be detected from "
                "conversations and stored automatically.*\n"
            )
            return "\n".join(lines)

        if depth == "light":
            from datetime import UTC, datetime

            now = datetime.now(UTC)
            stale = 0
            for g in goals:
                updated_at = g.get("updated_at") or g.get("created_at") or ""
                if updated_at:
                    try:
                        days = (now - datetime.fromisoformat(updated_at)).days
                        if days >= 7:
                            stale += 1
                    except (ValueError, TypeError):
                        pass
            summary = f"{len(goals)} active goals"
            if stale:
                summary += f" ({stale} stale)"
            titles = ", ".join(g.get("title", "?")[:40] for g in goals[:3])
            if len(goals) > 3:
                titles += f", +{len(goals) - 3} more"
            return f"## User Goals\n{summary}: {titles}\n"

        from datetime import UTC, datetime

        from genesis.db.crud import ego as ego_crud

        now = datetime.now(UTC)

        # Group goals into hierarchy: top-level, children, orphans
        active_ids = {g["id"] for g in goals}
        top_level = []
        children_by_parent: dict[str, list[dict]] = {}
        for g in goals:
            pid = g.get("parent_goal_id")
            if not pid:
                top_level.append(g)
            elif pid in active_ids:
                children_by_parent.setdefault(pid, []).append(g)
            else:
                # Orphan: parent not in active list — render at top level
                top_level.append(g)

        async def _render_goal(g: dict, prefix: str = "- ") -> None:
            goal_id = g.get("id", "?")
            priority = g.get("priority", "medium")
            title = g.get("title", "?")[:120]
            category = g.get("category", "")
            goal_type = g.get("goal_type", "milestone")
            type_tag = " [continuous]" if goal_type == "continuous" else ""

            # Staleness
            updated_at = g.get("updated_at") or g.get("created_at") or ""
            stale_str = ""
            if updated_at:
                try:
                    updated = datetime.fromisoformat(updated_at)
                    days_since = (now - updated).days
                    if days_since >= 7:
                        stale_str = f" STALE ({days_since}d)"
                except (ValueError, TypeError):
                    pass

            # Latest progress note
            progress_str = ""
            progress_notes_raw = g.get("progress_notes", "[]")
            try:
                import json

                notes = (
                    json.loads(progress_notes_raw)
                    if isinstance(progress_notes_raw, str)
                    else progress_notes_raw
                )
                if notes and isinstance(notes, list):
                    latest = notes[-1]
                    note_text = (
                        latest.get("note", str(latest)) if isinstance(latest, dict) else str(latest)
                    )
                    progress_str = f' | Last: "{note_text[:60]}"'
            except (json.JSONDecodeError, TypeError):
                pass

            # Proposal outcome summary
            proposal_str = ""
            try:
                summary = await ego_crud.get_goal_proposal_summary(
                    self._db,
                    goal_id,
                )
                if summary:
                    parts = [f"{count} {status}" for status, count in summary.items()]
                    proposal_str = f" | Proposals: {', '.join(parts)}"
            except Exception:
                pass

            header = (
                f"{prefix}[{priority.upper()}] **{title}** (id={goal_id}, {category}){type_tag}"
            )
            detail_parts = [p for p in [stale_str, progress_str, proposal_str] if p]
            if detail_parts:
                detail = "".join(detail_parts).lstrip(" |")
                indent = "  " if prefix == "- " else "    "
                lines.append(f"{header}\n{indent}{detail}")
            else:
                lines.append(header)

        # Render: top-level goals with children indented beneath
        for g in top_level:
            await _render_goal(g, prefix="- ")
            for child in children_by_parent.get(g["id"], []):
                await _render_goal(child, prefix="  ↳ ")

        lines.append("")
        return "\n".join(lines)

    async def _user_directives_section(self, *, depth: str = "deep") -> str:
        """User directives — explicit user instructions for the ego.

        Renders active user_ego directives (empty string when none). The query
        + age computation + render live in the shared build_directives_section
        helper.
        """
        from genesis.ego.directives_context import build_directives_section

        return await build_directives_section(
            self._db,
            "user_ego",
            framing=(
                "*The user flagged these as important. Factor them into your "
                "thinking — but you decide what to propose.*\n"
            ),
            error_body="*User directives unavailable (query error — see logs).*",
        )

    async def _settled_decisions_section(self, *, depth: str = "deep") -> str:
        """Settled user decisions — durable rulings from proposal rejections
        and conversational capture. Always rendered (never skipped or
        compacted); empty string when none exist."""
        try:
            from genesis.db.crud import ego as ego_crud

            decisions, total = await ego_crud.list_active_decisions(
                self._db,
                ego_target="user_ego",
                limit=7,
            )
        except Exception:
            logger.warning("Failed to query settled decisions", exc_info=True)
            return (
                "## Settled Decisions\n\n"
                "*Settled decisions unavailable (query error — see logs).*\n"
            )

        if not decisions:
            return ""

        lines = ["## Settled Decisions\n"]
        lines.append(
            "*User rulings — constraints, not signals. Do not re-propose, "
            "re-litigate, or engineer workarounds for anything below. Only "
            "the user can supersede a ruling; if you believe circumstances "
            "have changed, ASK — never act on the assumption.*\n"
        )
        for d in decisions:
            when = (d.get("last_reaffirmed_at") or d.get("created_at") or "?")[:10]
            reaff = d.get("reaffirm_count") or 0
            marker = f" (reaffirmed ×{reaff})" if reaff else ""
            lines.append(f"- [{when}]{marker} {d.get('content', '?')[:400]}")
        if total > len(decisions):
            lines.append(f"\n*(+{total - len(decisions)} older active rulings not shown)*")
        lines.append("")
        return "\n".join(lines)

    async def _world_snapshot_section(self, *, depth: str = "deep") -> str:
        """Synthesized view of the user's world — events, contacts, signals.

        Replaces the raw user-world observations section with a structured
        world snapshot that connects goals to events, contacts, and signals.
        """
        if depth == "light":
            try:
                from genesis.ego.world_snapshot import build as build_snapshot

                snapshot = await build_snapshot(self._db)
                # Count the snapshot's entries, not rendered lines: a signal
                # wrapped as untrusted content renders as three lines.
                items = (len(snapshot.goals) + len(snapshot.upcoming_events)
                         + len(snapshot.active_contacts) + len(snapshot.user_signals))
                return f"## User's World\n{items} items in world snapshot.\n"
            except Exception:
                return "## User's World\n*Snapshot not available.*\n"

        lines = ["## User's World\n"]

        try:
            from genesis.ego.world_snapshot import build as build_snapshot

            snapshot = await build_snapshot(self._db)
            rendered = snapshot.render()
            lines.append(rendered)
        except Exception:
            logger.debug("Failed to build world snapshot", exc_info=True)
            lines.append("*World snapshot not available.*\n")

        return "\n".join(lines)

    # Signals that track user activity — used to filter awareness tick
    # signals for the user ego's activity pulse section.  Shared source of
    # truth with the perception writer (genesis.awareness.types).
    _USER_FACING_SIGNALS = USER_FACING_SIGNALS

    # Human-readable interpretations for user-facing signal ranges.
    _SIGNAL_INTERPRETATIONS: dict[str, list[tuple[float, str]]] = {
        "user_goal_staleness": [
            (0.7, "oldest pending goal is significantly stale (14+ days)"),
            (0.3, "oldest pending goal is moderately stale (7-14 days)"),
            (0.0, "pending goals are relatively fresh"),
        ],
        # NOTE: user_session_pattern is a SYMMETRIC deviation score — both
        # drops and surges raise it. Interpretation text must stay
        # direction-neutral; the persisted baseline_note carries direction.
        "user_session_pattern": [
            (0.7, "user activity deviates significantly from their baseline"),
            (0.3, "user activity deviates somewhat from their baseline"),
            (0.0, "user activity is near their normal pattern"),
        ],
        "stale_pending_items": [
            (0.7, "several pending items are aging (3+ days)"),
            (0.3, "some pending items are aging"),
            (0.0, "pending items are fresh"),
        ],
    }

    @classmethod
    def _interpret_signal(cls, name: str, value: float) -> str | None:
        """Return a human-readable interpretation, or None to skip."""
        thresholds = cls._SIGNAL_INTERPRETATIONS.get(name)
        if thresholds:
            for threshold, text in thresholds:
                if value >= threshold:
                    return text
            return None
        # Default: just show the raw value for known user-facing signals
        if isinstance(value, float):
            return f"{value:.2f}"
        return str(value)

    async def _user_activity_pulse_section(self, *, depth: str = "deep") -> str:
        """User activity signals — interpreted for ego decision-making.

        Queries the latest awareness tick and surfaces user-facing signal
        values as prose. Signals at 0.0 are skipped (nothing noteworthy).
        """
        lines = ["## User Activity Pulse\n"]

        try:
            cursor = await self._db.execute(
                "SELECT signals_json, created_at "
                "FROM awareness_ticks "
                "ORDER BY created_at DESC LIMIT 1"
            )
            row = await cursor.fetchone()
        except Exception:
            logger.error("Failed to query awareness_ticks", exc_info=True)
            lines.append("*No awareness data available.*\n")
            return "\n".join(lines)

        if not row:
            lines.append("*No awareness ticks recorded.*\n")
            return "\n".join(lines)

        signals_json, created_at = row

        if depth == "light":
            return f"## User Activity Pulse\nLatest tick: {created_at[:16]}\n"

        try:
            signals = json.loads(signals_json) if signals_json else {}
        except (json.JSONDecodeError, TypeError):
            signals = {}

        # Normalize list format to dict (same as genesis_context.py)
        if isinstance(signals, list):
            signals = {s["name"]: s for s in signals if isinstance(s, dict) and "name" in s}

        # Filter to user-facing signals with non-zero values
        pulse_items: list[str] = []
        for sig_name in sorted(self._USER_FACING_SIGNALS):
            sig_info = signals.get(sig_name)
            if not sig_info:
                continue
            value = sig_info.get("value", 0.0) if isinstance(sig_info, dict) else sig_info
            if not isinstance(value, (int, float)) or value == 0.0:
                continue
            interpretation = self._interpret_signal(sig_name, float(value))
            if interpretation:
                label = sig_name.replace("_", " ").title()
                item = f"- **{label}**: {interpretation} (signal: {value:.2f})"
                note = sig_info.get("baseline_note") if isinstance(sig_info, dict) else None
                if note:
                    item += f" — {note}"
                pulse_items.append(item)

        if not pulse_items:
            lines.append("*All user activity signals nominal.*\n")
        else:
            ts = created_at[:16] if created_at else "?"
            lines.append(f"*From latest awareness tick ({ts}):*\n")
            lines.extend(pulse_items)

        lines.append("")
        return "\n".join(lines)

    async def _recent_conversations_section(self, *, depth: str = "deep") -> str:
        """What the user has been working on — from cc_sessions."""
        if depth == "light":
            try:
                cursor = await self._db.execute(
                    "SELECT COUNT(*) FROM cc_sessions "
                    "WHERE source_tag = 'foreground' "
                    "AND started_at >= datetime('now', '-48 hours') "
                    "AND topic != ''"
                )
                row = await cursor.fetchone()
                count = row[0] if row else 0
                return f"## Recent Conversations (48h)\n{count} sessions.\n"
            except Exception:
                return "## Recent Conversations (48h)\n*Not available.*\n"

        lines = ["## Recent Conversations (48h)\n"]

        try:
            cursor = await self._db.execute(
                "SELECT topic, source_tag, model, started_at "
                "FROM cc_sessions "
                "WHERE source_tag = 'foreground' "
                "AND started_at >= datetime('now', '-48 hours') "
                "AND topic != '' "
                "ORDER BY started_at DESC "
                "LIMIT 10"
            )
            rows = await cursor.fetchall()
        except Exception:
            logger.error("Failed to query cc_sessions", exc_info=True)
            lines.append("*Could not query recent sessions.*\n")
            return "\n".join(lines)

        if not rows:
            lines.append("*No foreground sessions in last 48h.*\n")
            return "\n".join(lines)

        lines.append(f"**{len(rows)} sessions** (most recent first):\n")
        for topic, _source_tag, model, started_at in rows:
            short_topic = topic[:200] + "..." if len(topic) > 200 else topic
            short_topic = short_topic.replace("\n", " ")
            ts = started_at[:16] if started_at else "?"
            domain = " [Genesis internal]" if _is_genesis_internal(short_topic) else ""
            lines.append(f"- [{ts}] ({model}) {short_topic}{domain}")

        lines.append(
            "\nSessions marked [Genesis internal] are system development work — "
            "the Genesis ego's domain. Focus on user-facing threads only.\n"
        )
        return "\n".join(lines)

    async def _backlog_summary_section(self, *, depth: str = "deep") -> str:
        """Inbox, recon, and pending item backlogs."""
        counts: list[tuple[str, int, str | None]] = []  # (label, count, oldest)

        # Inbox: pending/processing items
        try:
            cursor = await self._db.execute(
                "SELECT COUNT(*), MIN(created_at) FROM inbox_items "
                "WHERE status NOT IN ('completed', 'failed', 'superseded')"
            )
            row = await cursor.fetchone()
            if row and row[0] > 0:
                age = self._days_ago(row[1])
                counts.append(("Inbox", row[0], age))
        except Exception:
            pass  # Table may not exist

        # Recon findings: unresolved
        try:
            cursor = await self._db.execute(
                "SELECT COUNT(*), MIN(created_at) FROM observations "
                "WHERE type = 'finding' AND resolved = 0"
            )
            row = await cursor.fetchone()
            if row and row[0] > 0:
                age = self._days_ago(row[1])
                counts.append(("Recon findings", row[0], age))
        except Exception:
            pass

        # Follow-ups awaiting user input
        try:
            cursor = await self._db.execute(
                "SELECT COUNT(*), MIN(created_at) FROM follow_ups "
                "WHERE status = 'pending' "
                "AND strategy = 'user_input_needed' "
                # Strict user_world: only items genuinely awaiting the USER's
                # input (excludes internal-dev backlog parked under this strategy
                # and any tabled rows).
                "AND domain = 'user_world' AND kind = 'follow_up'"
            )
            row = await cursor.fetchone()
            if row and row[0] > 0:
                age = self._days_ago(row[1])
                counts.append(("Awaiting user input", row[0], age))
        except Exception:
            pass

        if depth == "light":
            if not counts:
                return "## Backlogs\n*All clear.*\n"
            parts = [f"{label}: {count}" for label, count, _ in counts]
            return f"## Backlogs\n{' | '.join(parts)}\n"

        lines = ["## Backlogs\n"]
        if not counts:
            lines.append("*All backlogs clear.*\n")
        else:
            for label, count, oldest in counts:
                age_str = f" (oldest: {oldest})" if oldest else ""
                lines.append(f"- **{label}**: {count} pending{age_str}")

        lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _days_ago(iso_timestamp: str | None) -> str | None:
        """Convert ISO timestamp to 'Xd ago' string."""
        if not iso_timestamp:
            return None
        try:
            dt = datetime.fromisoformat(iso_timestamp)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            days = (datetime.now(UTC) - dt).days
            if days == 0:
                return "today"
            if days == 1:
                return "1d ago"
            return f"{days}d ago"
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _parse_ts(iso_timestamp: str | None) -> datetime | None:
        """Parse a stored timestamp, assuming UTC when it carries no zone."""
        if not iso_timestamp:
            return None
        try:
            dt = datetime.fromisoformat(iso_timestamp)
        except (ValueError, TypeError):
            return None
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt

    @classmethod
    def _escalation_age(
        cls, iso_timestamp: str | None, *, now: datetime | None = None
    ) -> str:
        """Hour-granular age for an escalation ('16h ago').

        The escalation window is 48h, so a day-granular label ('today') would
        hide exactly the ordering this section has to expose: a claim from 16
        hours ago against its correction from one hour ago.
        """
        dt = cls._parse_ts(iso_timestamp)
        if dt is None:
            return "?"
        ref_now = now if now is not None else datetime.now(UTC)
        hours = int((ref_now - dt).total_seconds() // 3600)
        if hours < 1:
            return "<1h ago"
        if hours < 48:
            return f"{hours}h ago"
        return f"{hours // 24}d ago"

    # Pure-infrastructure keywords — escalations containing these are
    # filtered from the user ego's view.  The genesis ego handles infra;
    # the user ego only sees user-impacting escalations.
    _INFRA_ESCALATION_KEYWORDS = frozenset(
        {
            "cost_unknown",
            "dream cycle",
            "deepseek",
            "provider fail",
            "circuit breaker",
            "qdrant",
            "heartbeat",
            "dead letter",
            "watchdog",
            "systemd",
            "memory growth",
        }
    )

    # Generic categories carry no topic distinction (for example, the ego
    # session writer sets source="genesis_ego" and category="escalation" on
    # every escalation). Rows with these categories are listed with their ages
    # but never participate in supersession matching or peer retention.
    _GENERIC_ESCALATION_CATEGORIES = frozenset({None, "", "escalation"})

    async def _genesis_escalations_section(
        self, *, depth: str = "deep", receipt_ids: list[str] | None = None,
    ) -> str:
        """Escalations from the Genesis ego that need user ego attention.

        Pure infrastructure escalations (matching ``_INFRA_ESCALATION_KEYWORDS``)
        are filtered out — the genesis ego owns those.  The user ego only sees
        escalations with potential user impact (outreach failures, dispatch
        issues, etc.).

        Escalations carry no supersession link, so an older, confidently-worded
        one can outrank a newer, hedged one that corrects it purely by priority
        ordering.  The fix here is the cheapest of the issue's options: surface
        every escalation with its age and flag a newer one from the same source
        and category as possibly superseding an older one, so the reader sees
        the conflict instead of only the winner.

        The ``LIMIT 10`` below is only the primary display selection.  Newer
        same-source and category peers of displayed rows are fetched afterwards
        and retained alongside them, so a lower-priority correction is not lost
        merely because ten higher-priority rows filled the primary selection.
        """
        lines = ["## Genesis Ego Escalations\n"]
        now = datetime.now(UTC)
        cutoff = (now - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")

        try:
            cursor = await self._db.execute(
                "SELECT id, source, content, priority, created_at, retrieved_count, category "
                "FROM observations "
                "WHERE resolved = 0 "
                "AND type = 'escalation_to_user_ego' "
                "AND created_at >= ? "
                "ORDER BY "
                "  CASE priority "
                "    WHEN 'critical' THEN 0 "
                "    WHEN 'high' THEN 1 "
                "    WHEN 'medium' THEN 2 "
                "    ELSE 3 "
                "  END, "
                "  (retrieved_count > 0), "
                "  created_at DESC "
                "LIMIT 10",
                (cutoff,),
            )
            rows = await cursor.fetchall()
        except Exception:
            logger.error("Failed to query escalations", exc_info=True)
            lines.append("*Could not query escalations.*\n")
            return "\n".join(lines)

        # Read-receipt (non-fatal) for EVERY row the query pulled, recorded
        # before the infra filter below. A filtered row used to keep
        # retrieved_count at 0, so `(retrieved_count > 0)` sorted it
        # unread-first forever: it was selected, hidden, and selected again,
        # permanently holding one of the LIMIT slots against rows the user
        # actually needs to see. The row was read this cycle even when its
        # text is not shown; the receipt says so. r[0] is the observation id.
        async def _record_receipts(fetched: list) -> None:
            if not fetched:
                return
            if receipt_ids is not None:
                receipt_ids.extend(row[0] for row in fetched)
            else:
                try:
                    from genesis.db.crud import observations as _obs_crud

                    await _obs_crud.increment_retrieved_batch(
                        self._db, [r[0] for r in fetched],
                    )
                except Exception:
                    logger.debug(
                        "Failed to record escalation read-receipts", exc_info=True,
                    )

        await _record_receipts(rows)
        primary_ids = [r[0] for r in rows]

        # Filter out pure infrastructure escalations — the genesis ego
        # handles those.  Keep escalations with user-facing impact.
        # (id is r[0] now, so content is r[2].)
        rows = [
            r for r in rows if not any(kw in r[2].lower() for kw in self._INFRA_ESCALATION_KEYWORDS)
        ]

        if rows:
            # Include newer same-source peers before supersession is judged.
            # The LIMIT 10 above is only the primary display selection: a
            # newer medium-priority correction to a displayed older claim
            # sorts after ten high-priority rows, so it fell outside the
            # LIMIT and the older claim was shown unflagged. Priority sorts
            # before receipt state, so read receipts do not rescue the
            # correction on later builds either. Fetching peers of the
            # *displayed* (post-filter) rows and retaining them alongside
            # those rows keeps conflicting entries together, even when that
            # takes the section past ten rows.
            oldest_by_key: dict[tuple[str, str | None], datetime] = {}
            for _id, source, _content, _priority, created_at, _retrieved, category in rows:
                if category in self._GENERIC_ESCALATION_CATEGORIES:
                    continue
                ts = self._parse_ts(created_at)
                key = (source, category)
                if ts is not None and (
                    key not in oldest_by_key or ts < oldest_by_key[key]
                ):
                    oldest_by_key[key] = ts

            if oldest_by_key:
                key_clauses = " OR ".join("(source = ? AND category IS ?)" for _ in oldest_by_key)
                key_params = [val for pair in oldest_by_key for val in pair]
                id_placeholders = ", ".join("?" for _ in primary_ids)
                try:
                    peer_cursor = await self._db.execute(
                        "SELECT id, source, content, priority, created_at, "  # noqa: S608 -- fixed placeholder clauses
                        "retrieved_count, category "
                        "FROM observations "
                        "WHERE resolved = 0 "
                        "AND type = 'escalation_to_user_ego' "
                        "AND created_at >= ? "
                        f"AND ({key_clauses}) "
                        f"AND id NOT IN ({id_placeholders}) "
                        "ORDER BY created_at DESC",
                        [cutoff, *key_params, *primary_ids],
                    )
                    peers = await peer_cursor.fetchall()
                except Exception:
                    logger.debug(
                        "Failed to fetch newer same-source/category escalations",
                        exc_info=True,
                    )
                    peers = []

                # "Newer" is judged with the same parser as the supersession
                # marks below, and only against the oldest displayed row of
                # the same (source, category) — a peer from another category
                # or older than every displayed row cannot supersede it.
                peers = [
                    p for p in peers
                    if (peer_ts := self._parse_ts(p[4])) is not None
                    and (p[1], p[6]) in oldest_by_key
                    and peer_ts > oldest_by_key[(p[1], p[6])]
                ]
                if peers:
                    await _record_receipts(peers)
                    peers = [
                        p for p in peers
                        if not any(
                            kw in p[2].lower()
                            for kw in self._INFRA_ESCALATION_KEYWORDS
                        )
                    ]
                if peers:
                    priority_rank = {"critical": 0, "high": 1, "medium": 2}

                    def _display_key(row: Any) -> tuple[int, bool, float]:
                        ts = self._parse_ts(row[4])
                        return (
                            priority_rank.get(row[3], 3),
                            bool(row[5] and row[5] > 0),
                            -ts.timestamp() if ts is not None else float("inf"),
                        )

                    rows = sorted([*rows, *peers], key=_display_key)

        if not rows:
            lines.append("*No escalations from Genesis ego.*\n")
            return "\n".join(lines)

        # Supersession marks. The rows are listed in priority-first order, so
        # an older, higher-priority escalation can be shown above a newer one
        # from the same source that corrects it. "Newer" is a fact about
        # created_at, not about where priority sorting put a row: a row is
        # flagged when a NEWER same-source escalation is listed anywhere,
        # because the reader may otherwise read the older claim as current.
        # This is a marker, not a resolution: without a contradiction signal
        # (which the writer cannot currently set) both stay visible.
        newest_by_key: dict[tuple[str, str | None], datetime] = {}
        for _id, source, _content, _priority, created_at, _retrieved, category in rows:
            if category in self._GENERIC_ESCALATION_CATEGORIES:
                continue
            ts = self._parse_ts(created_at)
            if ts is None:
                continue
            key = (source, category)
            if key not in newest_by_key or ts > newest_by_key[key]:
                newest_by_key[key] = ts

        def supersession_note(
            source: str, category: str | None, created_at: str | None
        ) -> str:
            if category in self._GENERIC_ESCALATION_CATEGORIES:
                return ""
            ts = self._parse_ts(created_at)
            newest = newest_by_key.get((source, category))
            if ts is None or newest is None or ts >= newest:
                return ""
            return " · possibly superseded: a newer escalation from this source and category is listed"

        if depth == "light":
            crit = sum(1 for r in rows if r[3] == "critical")
            high = sum(1 for r in rows if r[3] == "high")
            parts = [f"{len(rows)} escalations"]
            if crit:
                parts.append(f"{crit} critical")
            if high:
                parts.append(f"{high} high")
            return f"## Genesis Ego Escalations\n{', '.join(parts)}.\n"

        lines.append(f"**{len(rows)} escalations** needing your attention:\n")
        for _id, source, content, priority, created_at, _retrieved, category in rows:
            age = self._escalation_age(created_at, now=now)
            short = content[:300] + "..." if len(content) > 300 else content
            short = short.replace("\n", " ")
            lines.append(
                f"- [{age}] [{priority}] [{source}] {short}"
                f"{supersession_note(source, category, created_at)}"
            )

        lines.append(
            "\nThese are issues the Genesis ego couldn't resolve alone. "
            "Decide: fix it, escalate to user, or defer.\n"
        )
        return "\n".join(lines)

    async def _capabilities_section(self, *, depth: str = "deep") -> str:
        """What Genesis CAN do — prompts stretch thinking."""
        if not self._capabilities:
            return "## Genesis Capabilities\n*No capabilities registered.*\n"

        if depth == "light":
            return f"## Genesis Capabilities\n{len(self._capabilities)} capabilities available.\n"

        lines = ["## Genesis Capabilities\n"]

        # Just list capabilities briefly — the ego can explore via MCP
        for name, description in sorted(self._capabilities.items()):
            lines.append(f"- **{name}**: {description}")

        lines.append(
            "\nThink about which capabilities could serve the user that aren't being used enough.\n"
        )
        return "\n".join(lines)

    async def _follow_ups_section(self, *, depth: str = "deep") -> str:
        """Pending follow-ups the user ego should track."""
        lines = ["## Open Threads\n"]

        try:
            from genesis.db.crud import follow_ups as follow_up_crud

            # Strict user_world: the user (CEO) ego tracks the user's world only.
            # Scoping in SQL (before get_actionable's LIMIT) is what actually
            # surfaces the genuine user items — they're recent, so unscoped they
            # rank past the cap and never appear. Pinned/high-priority internal
            # items intentionally re-home to the cockpit, not the user ego.
            actionable = await follow_up_crud.get_actionable(
                self._db,
                domain="user_world",
            )
        except Exception:
            logger.error("Failed to query follow-ups", exc_info=True)
            lines.append("*Could not query follow-ups.*\n")
            return "\n".join(lines)

        if not actionable:
            lines.append("*No follow-ups requiring attention.*\n")
            return "\n".join(lines)

        if depth == "light":
            return f"## Open Threads\n{len(actionable)} follow-ups pending.\n"

        # Filter to user-relevant follow-ups (pinned items always shown)
        user_relevant = [
            fu
            for fu in actionable
            if fu.get("strategy") in ("ego_judgment", "user_input_needed")
            or fu.get("priority") in ("high", "critical")
            or fu.get("pinned")
        ]

        if not user_relevant:
            lines.append(
                f"*{len(actionable)} follow-ups exist but none require user ego attention.*\n"
            )
            return "\n".join(lines)

        lines.append(f"**{len(user_relevant)} items** needing attention:\n")
        for fu in user_relevant[:10]:
            fid = fu.get("id", "?")
            status = fu.get("status", "?")
            priority = fu.get("priority", "medium")
            content = fu.get("content", "")[:200]
            content = content.replace("\n", " ")
            strategy = fu.get("strategy", "?")
            blocked = fu.get("blocked_reason", "")

            pin_tag = " [pinned]" if fu.get("pinned") else ""
            line = f"- [id:{fid}] [{priority}/{status}]{pin_tag} **{strategy}**: {content}"
            if blocked:
                line += f" — BLOCKED: {blocked[:100]}"
            lines.append(line)

        lines.append("")
        return "\n".join(lines)

    _NEUTRAL_STATUS = NEUTRAL_STATUS  # single source of truth in ego.types

    async def _proposal_history_section(self, *, depth: str = "deep") -> str:
        """Recent proposal topics with neutral status for context.

        Split into Active and Recently Tried so active proposals are always
        visible. Shows WHAT was proposed and its lifecycle outcome using
        neutral labels (no judgment language). Also shows realist annotations
        when available. No aggregate scores, no user_response text —
        those trigger deference bias.
        """
        blind = getattr(self, "_blind_drafting", False)
        if depth == "light":
            try:
                active = 0
                if not blind:
                    cursor = await self._db.execute(
                        "SELECT COUNT(*) FROM ego_proposals "
                        "WHERE created_at >= datetime('now', '-7 days') "
                        "AND status IN ('pending', 'approved', 'executed') "
                        "AND (ego_source = 'user_ego_cycle' OR ego_source IS NULL)"
                    )
                    active = (await cursor.fetchone())[0]
                cursor2 = await self._db.execute(
                    "SELECT COUNT(*) FROM ego_proposals "
                    "WHERE created_at >= datetime('now', '-7 days') "
                    "AND status IN ('withdrawn', 'tabled', 'rejected', "
                    "'failed', 'expired') "
                    "AND (ego_source = 'user_ego_cycle' OR ego_source IS NULL)"
                )
                tried = (await cursor2.fetchone())[0]
                if blind:
                    return f"## Proposals\nRecently tried: {tried}\n"
                return f"## Proposals\nActive: {active} | Recently tried: {tried}\n"
            except Exception:
                return "## Proposals\n*Not available.*\n"

        lines: list[str] = []
        table_header = (
            "| Action | Topic | Outcome | Realist |\n|--------|-------|---------|---------|"
        )

        def _format_row(row) -> str:
            action_type = row["action_type"]
            content = row["content"]
            short = content[:100] + "..." if len(content) > 100 else content
            short = short.replace("\n", " ").replace("|", "/")
            status = self._NEUTRAL_STATUS.get(row["status"], row["status"])
            realist = ""
            if row["realist_verdict"]:
                realist = row["realist_verdict"]
                if row["realist_reasoning"]:
                    reason_short = row["realist_reasoning"][:60]
                    reason_short = reason_short.replace("|", "/")
                    realist = f"{realist}: {reason_short}"
            return f"| {action_type} | {short} | {status} | {realist} |"

        try:
            # Section 1: Active (pending) proposals — WITHHELD under blind drafting.
            if not blind:
                lines.append("## Active Proposals\n")
                cursor = await self._db.execute(
                    "SELECT action_type, content, status, realist_verdict, "
                    "realist_reasoning, created_at "
                    "FROM ego_proposals "
                    "WHERE created_at >= datetime('now', '-7 days') "
                    "AND status IN ('pending', 'approved', 'executed') "
                    "AND (ego_source = 'user_ego_cycle' OR ego_source IS NULL) "
                    "ORDER BY created_at DESC "
                    "LIMIT 15",
                )
                active_rows = await cursor.fetchall()

                if not active_rows:
                    lines.append("*No active proposals.*\n")
                else:
                    lines.append(table_header)
                    for row in active_rows:
                        lines.append(_format_row(row))
                    lines.append("")

            # Section 2: Recently tried (user ego only)
            lines.append("## Recently Tried (do not re-propose)\n")
            cursor2 = await self._db.execute(
                "SELECT action_type, content, status, realist_verdict, "
                "realist_reasoning, created_at "
                "FROM ego_proposals "
                "WHERE created_at >= datetime('now', '-7 days') "
                "AND status IN ('withdrawn', 'tabled', 'rejected', 'failed', 'expired') "
                "AND (ego_source = 'user_ego_cycle' OR ego_source IS NULL) "
                "ORDER BY created_at DESC "
                "LIMIT 10",
            )
            tried_rows = await cursor2.fetchall()

            if not tried_rows:
                lines.append("*No recently tried proposals.*\n")
            else:
                lines.append(table_header)
                for row in tried_rows:
                    lines.append(_format_row(row))
                lines.append("")

        except Exception:
            logger.warning("Failed to build proposal history section", exc_info=True)
            lines.append("*Proposal history unavailable (query error — see logs).*\n")

        return "\n".join(lines)

    @staticmethod
    def _proposal_age(iso_timestamp: str | None) -> str:
        """Short age label for a proposal: '<1h', '4h', '2d', etc."""
        if not iso_timestamp:
            return "?"
        try:
            dt = datetime.fromisoformat(iso_timestamp)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            delta = datetime.now(UTC) - dt
            if delta.days >= 1:
                return f"{delta.days}d"
            hours = int(delta.total_seconds() / 3600)
            if hours >= 1:
                return f"{hours}h"
            return "<1h"
        except (ValueError, TypeError):
            return "?"

    async def _proposal_board_section(self, *, depth: str = "deep") -> str:
        """Board (focus) + queue (pending) + approved + deferred."""
        from genesis.db.crud import ego as ego_crud

        lines: list[str] = []

        # ---- Fetch all pending proposals ----
        try:
            all_pending = await ego_crud.get_pending_queue(self._db, ego_source="user_ego_cycle")
        except Exception:
            logger.error("Failed to query pending proposals", exc_info=True)
            lines.append("## Proposal Board\n")
            lines.append("*Could not query pending proposals.*\n")
            return "\n".join(lines)

        if depth == "light":
            board = sum(1 for p in all_pending if p.get("rank") is not None)
            queue = len(all_pending) - board
            return (
                f"## Proposal Board\n"
                f"{board} on board, {queue} queued, "
                f"{len(all_pending)} total pending.\n"
            )

        board = [p for p in all_pending if p.get("rank") is not None]
        queue = [p for p in all_pending if p.get("rank") is None]

        # ---- Board (ranked focus) ----
        lines.append("## Proposal Board (Focus)\n")
        if board:
            lines.append(
                f"**{len(board)} proposal{'s' if len(board) != 1 else ''}** "
                f"on your board (ranked focus):\n"
            )
            for p in board:
                age = self._proposal_age(p.get("created_at"))
                content = (p.get("content") or "")[:150].replace("\n", " ")
                lines.append(
                    f"- [#{p['rank']}] **{p.get('action_type', '?')}** "
                    f"(id:{p['id']}) [{age}]: {content}"
                )
        else:
            lines.append("*Board is empty — no ranked focus items.*\n")

        # ---- Pending queue (unranked) ----
        if queue:
            lines.append("\n## Pending Queue\n")
            lines.append(
                f"**{len(queue)} more proposal{'s' if len(queue) != 1 else ''}** "
                f"awaiting user decision (unranked):\n"
            )
            for p in queue:
                age = self._proposal_age(p.get("created_at"))
                content = (p.get("content") or "")[:150].replace("\n", " ")
                lines.append(f"- (id:{p['id']}) [{age}] **{p.get('action_type', '?')}**: {content}")

        # Queue health
        total = len(all_pending)
        if total > 0:
            lines.append(f"\nQueue: {total} total pending.")
        if total > 10:
            lines.append("Queue growing — consider tabling items you no longer recommend.")

        # ---- Approved proposals ready for execution ----
        try:
            approved = await ego_crud.list_proposals(
                self._db, status="approved", limit=5, ego_source="user_ego_cycle"
            )
        except Exception:
            approved = []

        if approved:
            lines.append(f"\n**{len(approved)} approved proposals** (ready for execution):\n")
            for p in approved:
                content = (p.get("content") or "")[:150].replace("\n", " ")
                lines.append(f"- **{p.get('action_type', '?')}** (id:{p['id']}): {content}")
            lines.append(
                "\nYou can execute these by outputting execution_briefs "
                "with the proposal_id and dispatch instructions.\n"
            )
        else:
            lines.append("\n*No approved proposals awaiting execution.*\n")

        # ---- Deferred (tabled) proposals ----
        try:
            tabled = await ego_crud.get_tabled(self._db, ego_source="user_ego_cycle")
        except Exception:
            tabled = []

        if tabled:
            shown = tabled[:8]
            lines.append(f"\n**Deferred ({len(tabled)} tabled)**:\n")
            for p in shown:
                content = (p.get("content") or "")[:120].replace("\n", " ")
                lines.append(f"- (id:{p['id']}) **{p.get('action_type', '?')}**: {content}")
            if len(tabled) > 8:
                lines.append(f"- ... and {len(tabled) - 8} more")
            lines.append(
                "\nReview deferred items each cycle. Withdraw if genuinely "
                "stale, resurface to re-board if conditions changed.\n"
            )

        lines.append("")
        return "\n".join(lines)

    async def _execution_outcomes_section(self, *, depth: str = "deep") -> str:
        """Recent outcomes from ego-dispatched background sessions."""
        lines = ["## Recent Execution Outcomes (48h)\n"]

        try:
            cursor = await self._db.execute(
                "SELECT content, priority, created_at FROM observations "
                "WHERE type = 'execution_outcome' AND source = 'ego_dispatch' "
                "AND created_at >= datetime('now', '-48 hours') "
                "ORDER BY created_at DESC LIMIT 10"
            )
            rows = await cursor.fetchall()
        except Exception:
            logger.error("Failed to query execution outcomes", exc_info=True)
            lines.append("*Could not query execution outcomes.*\n")
            return "\n".join(lines)

        if not rows:
            lines.append("*No ego dispatch outcomes in last 48h.*\n")
            return "\n".join(lines)

        if depth == "light":
            return f"## Recent Execution Outcomes (48h)\n{len(rows)} outcomes.\n"

        lines.append(f"**{len(rows)} outcomes**:\n")
        for content, priority, created_at in rows:
            short = (content or "")[:200].replace("\n", " ")
            ts = (created_at or "?")[:16]
            lines.append(f"- [{ts}] [{priority}] {short}")

        lines.append("")
        return "\n".join(lines)

    async def _ego_question_section(self, *, depth: str = "deep") -> str:
        """Answers to questions THIS ego asked the user via the B3 questions
        channel (last 4h).

        Without this, the asking user ego never SEES the answer: the reply comes
        back as a reactive signal that only WAKES the cycle (its summary is not
        rendered into the focused prompt), and the durable answer lives only in
        an ego_question observation the user-ego context otherwise never reads.
        Surfaces every outcome — user_reply (the answer), no_reply/timeout, and
        not_delivered — so the ego can act on the answer or decide to re-ask.
        (Both egos may see these; questions are role-shared, not a security
        boundary. The genesis ego already surfaces them via its observations
        section.)
        """
        try:
            # Short window (4h ≈ 2-3 cycles): the reply also arrives as a
            # reactive signal that wakes the asking ego on the SAME cycle — this
            # durable section is the backup for that one cycle, not a standing
            # to-do. A long window would re-inject the same answer ~16× over 24h,
            # inviting duplicate action. (These observations are shared with the
            # genesis reader and carry no asker identity, so a per-asker
            # resolve-on-read would steal the other ego's answer — the bounded
            # window avoids that coupling.)
            cursor = await self._db.execute(
                "SELECT content, created_at FROM observations "
                "WHERE source = 'ego_question' AND resolved = 0 "
                # datetime() normalizes the stored ISO-8601 'T' separator to
                # SQLite's space form; a raw text compare treats every same-day
                # 'T' row as newer than the space-formatted cutoff ('T' > ' '),
                # so the 4h window would never actually bound (Codex #1499 P2#6).
                "AND datetime(created_at) >= datetime('now', '-4 hours') "
                "ORDER BY created_at DESC LIMIT 8"
            )
            rows = await cursor.fetchall()
        except Exception:
            logger.error("Failed to query ego question outcomes", exc_info=True)
            # Fail-soft: a query error must not blank the whole context.
            return ""

        if not rows:
            return ""  # rare — omit the section entirely rather than add noise

        header = "## Answers To Your Questions (4h)\n"
        if depth == "light":
            return f"{header}{len(rows)} update(s).\n"

        lines = [header, f"**{len(rows)} update(s)**:\n"]
        for content, created_at in rows:
            short = (content or "")[:400].replace("\n", " · ")
            ts = (created_at or "?")[:16]
            lines.append(f"- [{ts}] {short}")
        lines.append("")
        return "\n".join(lines)

    async def _goal_progress_section(self, *, depth: str = "deep") -> str:
        """Goal pursuit progress — executed proposals grouped by goal."""
        lines = ["## Goal Progress (7d)\n"]

        try:
            cursor = await self._db.execute(
                "SELECT p.goal_id, g.title, p.content, p.status, "
                "  p.user_response, p.created_at "
                "FROM ego_proposals p "
                "JOIN user_goals g ON p.goal_id = g.id "
                "WHERE p.goal_id IS NOT NULL "
                "AND p.status = 'executed' "
                "AND p.created_at >= datetime('now', '-7 days') "
                "ORDER BY p.created_at DESC "
                "LIMIT 15"
            )
            rows = await cursor.fetchall()
        except Exception:
            logger.error("Failed to query goal progress", exc_info=True)
            lines.append("*Could not query goal progress.*\n")
            return "\n".join(lines)

        if not rows:
            lines.append("*No goal-linked proposals executed recently.*\n")
            return "\n".join(lines)

        if depth == "light":
            goal_ids = {r[0] for r in rows}
            return (
                f"## Goal Progress (7d)\n"
                f"{len(rows)} executed proposals across {len(goal_ids)} goals.\n"
            )

        # Group by goal
        by_goal: dict[str, dict] = {}
        for goal_id, title, content, status, response, created in rows:
            by_goal.setdefault(goal_id, {"title": title, "items": []})
            # user_response format: "session:{id}|completed:{summary}" or "|failed:{summary}"
            resp = response or ""
            outcome = (
                "done" if "|completed:" in resp else "failed" if "|failed:" in resp else status
            )
            by_goal[goal_id]["items"].append(
                f"  - [{outcome}] {(content or '')[:100]} ({(created or '')[:10]})"
            )

        for gid, info in by_goal.items():
            lines.append(f"**{info['title']}** (id={gid})")
            lines.extend(info["items"])

        lines.append("")
        return "\n".join(lines)

    async def _goal_deep_dive_section(self, *, depth: str = "deep") -> str:
        """Deep dive on the focused goal — only rendered during goal_review.

        When the focus selector targets a specific goal (via focus_id),
        this section provides the ego with comprehensive context:
        - Full goal metadata
        - Complete progress note history (last 15)
        - All proposals linked to this goal (last 20, all statuses)
        """
        focus_id = getattr(self, "_current_focus_id", None)
        if depth in ("skip", "light") or not focus_id:
            return ""

        try:
            from genesis.db.crud import user_goals
        except ImportError:
            return ""

        try:
            goal = await user_goals.get_by_id(self._db, focus_id)
        except Exception:
            logger.warning(
                "Failed to fetch goal %s for deep dive", focus_id, exc_info=True
            )
            return (
                "## Goal Deep Dive\n\n"
                "*Goal deep dive unavailable (query error — see logs).*\n"
            )

        if not goal:
            return f"## Goal Deep Dive\n*Goal {focus_id} not found.*\n"

        lines = [f"## Goal Deep Dive: {goal.get('title', '?')}\n"]

        # Full goal metadata
        lines.append(f"- **ID**: {focus_id}")
        lines.append(f"- **Category**: {goal.get('category', '?')}")
        lines.append(f"- **Priority**: {goal.get('priority', '?')}")
        lines.append(f"- **Status**: {goal.get('status', '?')}")
        lines.append(f"- **Timeline**: {goal.get('timeline') or 'None set'}")
        lines.append(f"- **Created**: {(goal.get('created_at') or '?')[:10]}")
        lines.append(f"- **Last Updated**: {(goal.get('updated_at') or '?')[:10]}")
        lines.append(f"- **Confidence**: {goal.get('confidence', '?')}")
        if goal.get("description"):
            lines.append(f"- **Description**: {goal['description'][:300]}")
        lines.append("")

        # The ego's own last verdict on THIS goal — a write-back of the
        # previously write-only ego_cycle_outcomes.assessment, giving goal
        # reviews cross-cycle continuity ("what did I conclude last time?").
        try:
            from genesis.db.crud import ego as _ego_crud

            prior_assessment = await _ego_crud.get_latest_goal_assessment(
                self._db,
                focus_id,
            )
        except Exception:
            logger.debug("Failed to fetch prior goal assessment", exc_info=True)
            prior_assessment = None
        if prior_assessment:
            lines.append("### Your Last Assessment of This Goal\n")
            lines.append(prior_assessment.strip()[:800])
            lines.append("")

        # Full progress note history (last 15)
        import json as _json

        progress_raw = goal.get("progress_notes", "[]")
        try:
            notes = _json.loads(progress_raw) if isinstance(progress_raw, str) else progress_raw
        except (_json.JSONDecodeError, TypeError):
            notes = []

        if notes and isinstance(notes, list):
            lines.append("### Progress History\n")
            for note in notes[-15:]:
                if isinstance(note, dict):
                    date = note.get("date", "?")
                    text = note.get("note", str(note))[:200]
                else:
                    date = "?"
                    text = str(note)[:200]
                lines.append(f"- [{date}] {text}")
            if len(notes) > 15:
                lines.append(f"- ... and {len(notes) - 15} earlier entries")
            lines.append("")
        else:
            lines.append("### Progress History\n*No progress notes recorded.*\n")

        # All proposals linked to this goal (last 20, all statuses)
        try:
            cursor = await self._db.execute(
                "SELECT action_type, content, status, rationale, "
                "  created_at, user_response "
                "FROM ego_proposals "
                "WHERE goal_id = ? "
                "ORDER BY created_at DESC "
                "LIMIT 20",
                (focus_id,),
            )
            proposal_rows = await cursor.fetchall()
        except Exception:
            logger.debug("Failed to query proposals for goal %s", focus_id)
            proposal_rows = []

        if proposal_rows:
            from genesis.ego.types import NEUTRAL_STATUS

            lines.append("### Goal-Linked Proposals\n")
            for row in proposal_rows:
                action = row[0] or "?"
                content = (row[1] or "")[:150].replace("\n", " ")
                status = NEUTRAL_STATUS.get(row[2], row[2]) if row[2] else "?"
                created = (row[4] or "")[:10]
                lines.append(f"- [{created}] [{status}] **{action}**: {content}")
            lines.append("")
        else:
            lines.append("### Goal-Linked Proposals\n*No proposals for this goal.*\n")

        # Stuck diagnosis: effort spent (>= N executed proposals) but the goal
        # is still active and hasn't advanced. Prompt the ego to diagnose WHY
        # rather than propose more of the same — framed as a hypothesis, NOT a
        # verdict, and explicitly NOT "just close it" (anti-timidity guardrail).
        # Count via the unbounded per-status summary (NOT the capped display
        # rows above) so this matches the cadence scanner's classification.
        from genesis.db.crud import ego as _ego_crud
        from genesis.ego.types import GOAL_STUCK_EXECUTED_THRESHOLD

        _summary = await _ego_crud.get_goal_proposal_summary(self._db, focus_id)
        executed_count = _summary.get("executed", 0)
        if executed_count >= GOAL_STUCK_EXECUTED_THRESHOLD and goal.get("status") == "active":
            lines.append(
                "### ⚠ Stuck Signal\n"
                f"This goal has **{executed_count} executed proposals** but is "
                "still `active` and hasn't advanced (last updated "
                f"{(goal.get('updated_at') or '?')[:10]}). Effort is being spent "
                "without progress. **Diagnose WHY** before proposing more of the "
                "same: wrong strategy? an unaddressed blocker? does it need "
                "decomposing into subgoals, or a fundamentally different "
                "approach? Do NOT simply recommend closing it to clear this "
                "signal — that avoids the problem rather than solving it.\n"
            )

        # Subgoals: show children if this is a parent goal
        try:
            from genesis.db.crud import user_goals as ug_crud

            children = await ug_crud.list_children(
                self._db,
                focus_id,
                include_achieved=True,
            )
            if children:
                lines.append("### Subgoals\n")
                for ch in children:
                    ch_status = ch.get("status", "?")
                    ch_title = (ch.get("title") or "?")[:100]
                    ch_id = ch.get("id", "?")
                    lines.append(f"- [{ch_status}] **{ch_title}** (id={ch_id})")
                lines.append("")
        except Exception:
            logger.debug("Failed to query subgoals for %s", focus_id)

        # Parent context: if this is a child goal, show parent
        if goal.get("parent_goal_id"):
            try:
                parent = await user_goals.get_by_id(
                    self._db,
                    goal["parent_goal_id"],
                )
                if parent:
                    lines.append(
                        f"### Parent Goal\n"
                        f"**{parent.get('title', '?')}** "
                        f"(id={parent.get('id', '?')}, "
                        f"{parent.get('status', '?')})\n"
                    )
            except Exception:
                pass

        lines.append("")
        return "\n".join(lines)

    async def _capability_performance_section(self, *, depth: str = "deep") -> str:
        """Your track record — domain confidence from multiple data sources.

        Framed as context for better proposals, NOT as a limiter.
        The realist gate handles feasibility; this informs confidence calibration.
        """
        lines = ["## Your Track Record\n"]

        try:
            from genesis.db.crud import capability_map as cap_crud
            from genesis.ego import _capability_render as _cap_render

            entries = await cap_crud.get_prompt_rows(self._db)
        except Exception:
            logger.warning("Failed to query capability performance", exc_info=True)
            lines.append(
                "*Capability performance unavailable (query error — see logs).*\n"
            )
            return "\n".join(lines)

        if not entries:
            # Two DIFFERENT states reach here and must not produce the same
            # sentence: a genuinely empty map, and a full map whose every row
            # failed a bar. Each message is a false claim in the other's
            # situation, so the count decides which is rendered.
            total = await _cap_render.safe_count(self._db)
            _unusable = await _cap_render.safe_count_unusable(self._db)
            lines.append(_cap_render.empty_state_note(
                total,
                empty="*No track record yet — the map is empty.*\n",
                filtered="*No qualifying track record ({total} domains present; "
                         "stale or thin rows are not shown).*\n",
                unknown="*No qualifying track record (count unavailable — "
                        "see logs).*\n",
                unusable=_unusable,
            ))
            return "\n".join(lines)

        if depth == "light":
            # The dropped-row report belongs on THIS branch too, not only on
            # the empty and deep ones. A corrupt or future-dated row is just as
            # excluded here, and this branch renders no table -- so nothing else
            # on the page hints that anything went missing. `unusable_note` is
            # also what LOGS, so omitting it left the operator with no signal on
            # this path at all.
            #
            # The sentence itself is SHARED with genesis_context's light branch:
            # it is the entire claim on a branch that renders no table, so the
            # two must not drift into wording one qualifies and the other does
            # not.
            _light_clause = _cap_render.unusable_note(
                await _cap_render.safe_count_unusable(self._db)
            )
            # Built from `lines`, which already holds the header. Writing the
            # header a second time here is the same duplication this change
            # removed one level down for the sentence -- rename one copy and
            # the two depths emit different headers for the same section.
            return "\n".join(
                [*lines, _cap_render.qualifying_subset_line(entries, _light_clause) + "\n"]
            )

        _TREND_ICONS = {"improving": "+", "declining": "-", "stable": "="}

        lines.append("| Domain | Confidence | Trend | Evidence |")
        lines.append("|--------|-----------|-------|----------|")
        for e in entries[:12]:
            domain = e.get("domain", "?")
            conf = e.get("confidence", 0.0)
            trend = e.get("trend", "stable")
            evidence = (e.get("evidence_summary") or "")[:80].replace("|", "/")
            icon = _TREND_ICONS.get(trend, "=")
            lines.append(f"| {domain} | {conf:.0%} | {icon} | {evidence} |")

        _clause = _cap_render.unusable_note(
            await _cap_render.safe_count_unusable(self._db)
        )
        if _clause:
            lines.append(f"*{_clause.strip()}*")

        lines.append(
            "\nUse this to calibrate confidence on proposals. High-confidence "
            "domains deserve ambitious proposals. Low-confidence domains may "
            "benefit from smaller, incremental actions.\n"
        )
        return "\n".join(lines)

    async def _recurring_patterns_section(self, *, depth: str = "deep") -> str:
        """Detect recurring observation patterns (3+ occurrences in 72h).

        Groups unresolved observations by (type, category) and surfaces
        clusters that may warrant automation or systematic response.
        """
        lines = ["## Recurring Patterns (72h)\n"]

        try:
            # Exclude Genesis-internal observations — infrastructure, system_health,
            # performance, maintenance, security are genesis_ego's jurisdiction.
            # NULL categories pass through (ambiguous, not definitively Genesis-internal).
            # Uses canonical INTERNAL_OBS_TYPES from observations.py for type exclusion.
            from genesis.db.crud.observations import INTERNAL_OBS_TYPES

            _GENESIS_CATEGORIES = (
                "system_health",
                "infrastructure",
                "performance",
                "maintenance",
                "security",
            )
            cat_placeholders = ",".join("?" for _ in _GENESIS_CATEGORIES)
            type_placeholders = ",".join("?" for _ in INTERNAL_OBS_TYPES)
            cursor = await self._db.execute(
                "SELECT type, category, COUNT(*) AS cnt, "  # noqa: S608 - literal SQL fragments; values bound as parameters
                "  MAX(content) AS sample, MAX(created_at) AS latest "
                "FROM observations "
                "WHERE created_at >= datetime('now', '-3 days') "
                "  AND resolved = 0 "
                "  AND (category IS NULL "
                f"       OR category NOT IN ({cat_placeholders})) "
                f"  AND type NOT IN ({type_placeholders}) "
                "GROUP BY type, category "
                "HAVING cnt >= 3 "
                "ORDER BY cnt DESC "
                "LIMIT 5",
                (*_GENESIS_CATEGORIES, *INTERNAL_OBS_TYPES),
            )
            rows = await cursor.fetchall()
        except Exception:
            logger.error("Failed to query recurring patterns", exc_info=True)
            lines.append("*Could not query patterns.*\n")
            return "\n".join(lines)

        if not rows:
            lines.append("*No recurring patterns detected.*\n")
            return "\n".join(lines)

        if depth == "light":
            return f"## Recurring Patterns (72h)\n{len(rows)} patterns detected.\n"

        lines.append(f"**{len(rows)} pattern(s)** appearing 3+ times (may warrant automation):\n")
        for obs_type, category, cnt, sample, _latest in rows:
            cat_str = f"/{category}" if category else ""
            short = (sample or "")[:100].replace("\n", " ")
            if len(sample or "") > 100:
                short += "\u2026"
            lines.append(f"- **[{obs_type}{cat_str}]** \u00d7{cnt} \u2014 {short}")

        lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _output_contract_section(*, depth: str = "deep") -> str:
        """Remind the ego of its required output format."""
        return (
            "## Output Contract\n\n"
            "You MUST respond with valid JSON matching this structure:\n"
            "```json\n"
            "{\n"
            '  "proposals": [\n'
            "    {\n"
            '      "action_type": "investigate|outreach|maintenance|dispatch|config|recurring_pattern",\n'
            '      "action_category": "category for tracking",\n'
            '      "content": "what you want to do (specific and actionable)",\n'
            '      "rationale": "why this helps the user",\n'
            '      "confidence": 0.85,\n'
            '      "urgency": "low|normal|high|critical",\n'
            '      "alternatives": "what else you considered",\n'
            '      "memory_basis": "non-obvious memory that informed this (optional)"\n'
            "    }\n"
            "  ],\n"
            '  "notifications": [\n'
            "    {\n"
            '      "content": "what to tell the user (informational, no approval needed)",\n'
            '      "urgency": "low|normal|high"\n'
            "    }\n"
            "  ],\n"
            '  "questions": [\n'
            "    {\n"
            '      "content": "a direct question when you need the user\'s input or a decision — sent without approval; the reply comes back to you as a signal, and you\'ll see an observation if delivery or reply fails",\n'
            '      "urgency": "low|normal|high"\n'
            "    }\n"
            "  ],\n"
            '  "focus_summary": "one-line: what you are focused on for the user",\n'
            '  "resolved_follow_ups": [{"id": "follow_up_id", "resolution": "why resolved"}],\n'
            '  "resolved_directives": [{"id": "directive_id", "resolution": "what you decided"}],\n'
            '  "intentions": {"review": [{"id": "...", "action": "keep|fire|withdraw|renew"}], '
            '"new": [{"content": "...", "trigger_condition": "...", "reasoning": "..."}]},\n'
            '  "goal_assessment": "free-text analysis of the focused goal (goal_review cycles only)",\n'
            '  "goal_status_recommendation": "continue|pause|deprioritize|close (goal_review cycles only)"\n'
            "}\n"
            "```\n\n"
            "If you have nothing to propose, return an empty proposals "
            "array. The focus_summary is always required.\n"
        )
