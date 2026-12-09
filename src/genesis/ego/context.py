"""Ego context builder — assembles EGO_CONTEXT.md from live system state.

The ego gets the same base context as any foreground session (SOUL.md,
USER.md, STEERING.md) plus this operational briefing. This module builds
the briefing from live data sources.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import aiosqlite

ContextSections = list[tuple[str, str]]
ContextReceipts = dict[str, list[str]]

logger = logging.getLogger(__name__)


class EgoContextBuilder:
    """Builds the EGO_CONTEXT.md operational briefing for the ego session.

    Reads from:
    - HealthDataService.snapshot() for live subsystem state
    - capabilities.json for registered capabilities
    - awareness_ticks for recent signal values
    - observations for unresolved items
    - ego_proposals for recent proposal history
    - ego_cycles for recent cycle outputs (compacted + recent)
    """

    def __init__(
        self,
        *,
        db: aiosqlite.Connection,
        health_data: Any | None = None,
        capabilities: dict[str, str] | None = None,
    ) -> None:
        self._db = db
        self._health_data = health_data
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
        """Assemble the full EGO_CONTEXT.md content.

        Parameters
        ----------
        context_weights:
            Per-section weight dict from the focus selector.
            Accepted for API compatibility with the unified loop, but this
            base class does not implement section filtering. Subclasses
            (UserEgoContextBuilder, GenesisEgoContextBuilder) implement it.
        focus_id:
            Optional target ID (e.g., goal_id) from the focus selector.
            Used by UserEgoContextBuilder for goal-specific deep dives.
        """
        return [
            ("title", "# EGO_CONTEXT — Operational Briefing\n"),
            ("identity",
            "*You are Genesis. This is the state of your world. "
            "What do you do?*\n"),
            ("capabilities", await self._capability_section()),
            ("system_health", await self._system_health_section()),
            ("signals", await self._signals_section()),
            ("observations", await self._observations_section()),
            ("follow_ups", await self._follow_ups_section()),
            ("proposal_history", await self._proposal_history_section()),
            ("intervention_history", await self._intervention_history_section()),
            ("self_model", await self._self_model_section()),
            ("output_contract", await self._output_contract_section()),
        ]

    # -- Section builders --

    async def _capability_section(self) -> str:
        """Registered capabilities with live status."""
        lines = ["## Capabilities\n"]
        if not self._capabilities:
            lines.append("*No capabilities registered.*\n")
            return "\n".join(lines)

        # Get bootstrap manifest for live status
        manifest = await self._get_bootstrap_manifest()

        for name, description in sorted(self._capabilities.items()):
            status = manifest.get(name, "unknown")
            icon = {"ok": "+", "degraded": "~"}.get(status, "!")
            lines.append(f"- [{icon}] **{name}**: {description} ({status})")

        lines.append("")
        return "\n".join(lines)

    async def _system_health_section(self) -> str:
        """Live system health from health_data snapshot."""
        lines = ["## System Health\n"]

        if not self._health_data:
            lines.append("*Health data service not available.*\n")
            return "\n".join(lines)

        try:
            snap = await self._health_data.snapshot()
        except Exception:
            logger.error("Failed to get health snapshot", exc_info=True)
            lines.append("*Health snapshot failed.*\n")
            return "\n".join(lines)

        # Infrastructure
        infra = snap.get("infrastructure", {})
        lines.append("### Infrastructure")
        for key, val in sorted(infra.items()):
            if isinstance(val, dict):
                status = val.get("status", "?")
                latency = val.get("latency_ms")
                detail = f"{status}"
                if latency is not None:
                    detail += f" ({latency:.0f}ms)"
                lines.append(f"- **{key}**: {detail}")
            else:
                lines.append(f"- **{key}**: {val}")

        # Resilience state
        resilience = snap.get("resilience", "unknown")
        lines.append(f"\n**Composite state**: {resilience}")

        # Queues
        queues = snap.get("queues", {})
        if queues:
            lines.append("\n### Queues")
            # A FAILED queue query leaves the producer's value None while the
            # KEY stays present, so `.get(name, 0)` never defaults — rendering
            # it raw puts the token "None" in this context, and defaulting it
            # to 0 states "nothing pending" for a depth nobody measured. Say
            # unknown; the snapshot's `errors` list carries the reason.
            deferred = queues.get("deferred_work")
            dead = queues.get("dead_letters")
            lines.append(
                f"- Deferred work: {'unknown' if deferred is None else deferred} pending"
            )
            lines.append(
                f"- Dead letter: {'unknown' if dead is None else dead} items"
            )

        # Surplus
        surplus = snap.get("surplus", {})
        if surplus:
            lines.append("\n### Surplus")
            lines.append(
                f"- Queue depth: {surplus.get('queue_depth', 0)}"
            )
            last_dispatch = surplus.get("last_dispatch")
            if last_dispatch:
                lines.append(f"- Last dispatch: {last_dispatch}")

        # User activity signals intentionally omitted — the cadence manager's
        # idle gate handles timing.  Showing the ego raw user-activity metrics
        # (last_user_message_age_s, recent_user_turns) triggers LLM deference
        # bias and self-suppression.  The ego should focus outward on the
        # system, not inward on the user's availability.

        lines.append("")
        return "\n".join(lines)

    async def _signals_section(self) -> str:
        """Recent awareness loop signal values."""
        lines = ["## Awareness Signals (latest tick)\n"]

        try:
            cursor = await self._db.execute(
                "SELECT signals_json, classified_depth, created_at "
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

        signals_json, depth, created_at = row
        lines.append(f"**Last tick**: {created_at} (depth: {depth})\n")

        try:
            signals = json.loads(signals_json) if signals_json else {}
        except (json.JSONDecodeError, TypeError):
            signals = {}

        # signals_json is stored as a list of {name, value, source} dicts,
        # not a dict keyed by name. Normalize to dict for display.
        if isinstance(signals, list):
            signals = {
                s["name"]: s
                for s in signals
                if isinstance(s, dict) and "name" in s
            }

        if signals:
            lines.append("| Signal | Value | Source |")
            lines.append("|--------|-------|--------|")
            for sig_name, sig_info in sorted(signals.items()):
                if isinstance(sig_info, dict):
                    val = sig_info.get("value", "?")
                    src = sig_info.get("source", "?")
                    if isinstance(val, float):
                        val = f"{val:.3f}"
                    lines.append(f"| {sig_name} | {val} | {src} |")
                else:
                    lines.append(f"| {sig_name} | {sig_info} | ? |")

        lines.append("")
        return "\n".join(lines)

    async def _observations_section(self) -> str:
        """Recent unresolved observations — what needs attention."""
        lines = ["## Unresolved Observations (last 48h, max 20)\n"]

        try:
            cursor = await self._db.execute(
                "SELECT source, type, category, content, priority, created_at "
                "FROM observations "
                "WHERE resolved = 0 "
                "AND type NOT IN ('micro_reflection', 'awareness_tick') "
                "AND created_at >= datetime('now', '-48 hours') "
                "ORDER BY "
                "  CASE priority "
                "    WHEN 'critical' THEN 0 "
                "    WHEN 'high' THEN 1 "
                "    WHEN 'medium' THEN 2 "
                "    ELSE 3 "
                "  END, "
                "  created_at DESC "
                "LIMIT 20"
            )
            rows = await cursor.fetchall()
        except Exception:
            logger.error("Failed to query observations", exc_info=True)
            lines.append("*Could not query observations.*\n")
            return "\n".join(lines)

        if not rows:
            lines.append("*No unresolved observations in last 48h.*\n")
            return "\n".join(lines)

        lines.append(f"**{len(rows)} items** (sorted by priority):\n")
        for source, obs_type, category, content, priority, _created_at in rows:
            # Truncate content to keep context manageable
            short = content[:200] + "..." if len(content) > 200 else content
            short = short.replace("\n", " ")
            cat_str = f"/{category}" if category else ""
            lines.append(
                f"- [{priority}] **{source}{cat_str}** ({obs_type}): "
                f"{short}"
            )

        # Surfacing awareness: how many observations await morning report delivery
        try:
            from genesis.db.crud.observations import unsurfaced_counts_by_priority
            counts = await unsurfaced_counts_by_priority(self._db)
            if counts:
                total = sum(counts.values())
                breakdown = ", ".join(
                    f"{c} {p}" for p, c in sorted(
                        counts.items(),
                        key=lambda x: {"critical": 0, "high": 1, "medium": 2}.get(x[0], 3),
                    ) if c > 0
                )
                lines.append(f"*Unsurfaced: {total} observations ({breakdown}) awaiting morning report.*\n")
        except Exception:
            pass  # surfaced_at column may not exist yet

        lines.append("")
        return "\n".join(lines)

    async def _follow_ups_section(self) -> str:
        """Pending and failed follow-ups that need ego attention."""
        lines = ["## Follow-ups Requiring Attention\n"]

        try:
            from genesis.db.crud import follow_ups as follow_up_crud

            actionable = await follow_up_crud.get_actionable(self._db)
        except Exception:
            logger.error("Failed to query follow-ups", exc_info=True)
            lines.append("*Could not query follow-ups.*\n")
            return "\n".join(lines)

        if not actionable:
            lines.append("*No follow-ups requiring attention.*\n")
            return "\n".join(lines)

        lines.append(f"**{len(actionable)} items** needing action:\n")
        for fu in actionable[:15]:  # Cap to avoid flooding context
            status = fu.get("status", "?")
            priority = fu.get("priority", "medium")
            content = fu.get("content", "")[:200]
            content = content.replace("\n", " ")
            source = fu.get("source", "?")
            strategy = fu.get("strategy", "?")
            blocked = fu.get("blocked_reason", "")

            pin_tag = " [pinned]" if fu.get("pinned") else ""
            line = f"- [{priority}/{status}]{pin_tag} ({source}) **{strategy}**: {content}"
            if blocked:
                line += f" — BLOCKED: {blocked[:100]}"
            lines.append(line)

        lines.append(
            "\nYou can RESOLVE follow-ups via resolved_follow_ups output. "
            "You CANNOT create new follow-ups — use proposals for actions "
            "and observations for noting things. Follow-ups are a user-facing "
            "tracking mechanism managed by foreground sessions only.\n"
        )
        return "\n".join(lines)

    def _format_proposal_row(
        self,
        action_type: str,
        category: str,
        content: str,
        status: str,
        response: str | None,
    ) -> str:
        """Format a single proposal row for the context table."""
        short = content[:60] + "..." if len(content) > 60 else content
        short = short.replace("\n", " ").replace("|", "/")
        # Parse outcome from user_response: "session:xxx|failed:reason"
        resp = response or ""
        if "|failed:" in resp:
            outcome = "FAILED: " + resp.split("|failed:", 1)[1][:60]
        elif "|completed:" in resp:
            outcome = "OK: " + resp.split("|completed:", 1)[1][:60]
        elif status == "executed" and resp and not resp.startswith("dispatching"):
            outcome = "dispatched"
        else:
            outcome = "—"
        outcome = outcome.replace("|", "/").replace("\n", " ")
        return f"| {action_type} | {category} | {status} | {outcome} | {short} |"

    async def _proposal_history_section(self) -> str:
        """Recent proposal outcomes for calibration.

        Split into two sections so active proposals are always visible
        regardless of how many withdrawn/tabled proposals exist.
        """
        lines = ["## Active Proposals\n"]
        table_header = (
            "| Action | Category | Status | Outcome | Content |\n"
            "|--------|----------|--------|---------|---------|"
        )

        try:
            # Section 1: Active proposals (pending, approved, executed)
            cursor = await self._db.execute(
                "SELECT action_type, action_category, content, status, "
                "user_response, created_at "
                "FROM ego_proposals "
                "WHERE created_at >= datetime('now', '-7 days') "
                "AND status IN ('pending', 'approved', 'executed') "
                "ORDER BY created_at DESC "
                "LIMIT 15"
            )
            active_rows = await cursor.fetchall()

            if not active_rows:
                lines.append("*No active proposals.*\n")
            else:
                lines.append(table_header)
                for row in active_rows:
                    lines.append(self._format_proposal_row(*row[:5]))
                lines.append("")

            # Section 2: Recently tried (withdrawn, tabled, rejected, failed)
            lines.append("## Recently Tried (do not re-propose)\n")
            cursor2 = await self._db.execute(
                "SELECT action_type, action_category, content, status, "
                "user_response, created_at "
                "FROM ego_proposals "
                "WHERE created_at >= datetime('now', '-7 days') "
                "AND status IN ('withdrawn', 'tabled', 'rejected', 'failed', 'expired') "
                "ORDER BY created_at DESC "
                "LIMIT 10"
            )
            tried_rows = await cursor2.fetchall()

            if not tried_rows:
                lines.append("*No recently tried proposals.*\n")
            else:
                lines.append(table_header)
                for row in tried_rows:
                    lines.append(self._format_proposal_row(*row[:5]))
                lines.append("")

        except Exception:
            lines.append("*No proposal history available.*\n")

        return "\n".join(lines)

    async def _intervention_history_section(self) -> str:
        """Recent intervention outcomes — what happened after proposals resolved."""
        lines = ["## Intervention History (7d)\n"]

        try:
            from genesis.db.crud import intervention_journal as journal_crud

            resolved = await journal_crud.recent_resolved(self._db, days=7, limit=10)
            pending = await journal_crud.unresolved_count(self._db)
        except Exception:
            lines.append("*No intervention data available.*\n")
            return "\n".join(lines)

        if not resolved and not pending:
            lines.append("*No interventions recorded yet.*\n")
            return "\n".join(lines)

        if resolved:
            lines.append("| Action | Expected | Outcome | Status |")
            lines.append("|--------|----------|---------|--------|")
            for entry in resolved:
                action = entry["action_type"]
                expected = (entry["expected_outcome"] or "—")[:60].replace("\n", " ").replace("|", "/")
                actual = (entry["actual_outcome"] or "—")[:60].replace("\n", " ").replace("|", "/")
                status = entry["outcome_status"]
                lines.append(f"| {action} | {expected} | {actual} | {status} |")
            lines.append("")

        if pending:
            lines.append(f"*{pending} proposals pending resolution.*\n")

        return "\n".join(lines)

    async def _self_model_section(self) -> str:
        """Capability self-portrait — what the ego is good/bad at."""
        lines = ["## Self-Model\n"]

        try:
            from genesis.db.crud import capability_map as cap_crud
            from genesis.ego import _capability_render as _cap_render
            entries = await cap_crud.get_prompt_rows(self._db)
        except Exception:
            # Distinguish a FAILURE from an empty map, and log it — rendering a
            # query error as "no data yet" hides the error from both the ego and
            # the operator.
            logger.warning("Failed to query capability map", exc_info=True)
            lines.append(
                "*Capability data unavailable (query error — see logs).*\n"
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
                empty="*No capability data yet — the map is empty.*\n",
                filtered="*No qualifying capability rows ({total} present; "
                         "stale or thin rows are not shown).*\n",
                unknown="*No qualifying capability rows (count unavailable — "
                        "see logs).*\n",
                unusable=_unusable,
            ))
            return "\n".join(lines)

        lines.append("| Domain | Confidence | Trend | Evidence |")
        lines.append("|--------|-----------|-------|----------|")
        for entry in entries[:15]:  # cap at 15 rows
            domain = entry["domain"]
            conf = f"{entry['confidence']:.0%}"
            trend = entry.get("trend", "stable")
            evidence = (entry.get("evidence_summary") or "—")[:80].replace("|", "/")
            lines.append(f"| {domain} | {conf} | {trend} | {evidence} |")

        # Rows that were dropped and cannot recover are reported HERE too, not
        # only when the table comes back empty. A malformed row alongside
        # healthy ones is exactly as invisible and exactly as permanent, and
        # that is the commoner case — wiring this into the empty branch alone
        # reported the rare state and stayed silent about the likely one.
        _clause = _cap_render.unusable_note(
            await _cap_render.safe_count_unusable(self._db)
        )
        if _clause:
            lines.append(f"*{_clause.strip()}*")

        lines.append("")
        return "\n".join(lines)

    async def _output_contract_section(self) -> str:
        """Remind the ego of its required output format."""
        return (
            "## Output Contract\n\n"
            "You MUST respond with valid JSON matching this structure:\n"
            "```json\n"
            "{\n"
            '  "proposals": [\n'
            "    {\n"
            '      "action_type": "investigate|outreach|maintenance|...",\n'
            '      "action_category": "category for graduation tracking",\n'
            '      "content": "what you want to do",\n'
            '      "rationale": "why",\n'
            '      "confidence": 0.85,\n'
            '      "urgency": "low|normal|high|critical",\n'
            '      "alternatives": "what else you considered"\n'
            "    }\n"
            "  ],\n"
            '  "focus_summary": "one-line: what Genesis is focused on",\n'
            '  "follow_ups": [],\n'
            '  "morning_report": "only if this is a morning trigger"\n'
            "}\n"
            "```\n\n"
            "If you have nothing to propose, return an empty proposals "
            "array. The focus_summary is always required.\n"
        )

    # -- Helpers --

    async def _get_bootstrap_manifest(self) -> dict[str, str]:
        """Get the bootstrap manifest from runtime if available."""
        try:
            from genesis.runtime import GenesisRuntime

            rt = GenesisRuntime.instance()
            return dict(rt._bootstrap_manifest) if rt else {}
        except Exception:
            return {}
