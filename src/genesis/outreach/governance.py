"""Deterministic governance gate — no LLM, purely config-driven checks."""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime, time

import aiosqlite

from genesis.env import user_timezone
from genesis.outreach.config import OutreachConfig
from genesis.outreach.types import (
    GovernanceResult,
    GovernanceVerdict,
    OutreachCategory,
    OutreachRequest,
)

logger = logging.getLogger(__name__)

_BYPASS_CATEGORIES = frozenset({OutreachCategory.BLOCKER, OutreachCategory.ALERT})
_MORNING_REPORT_SIGNAL = "morning_report"

# Per-signal_type dedup windows (hours).  Prevents awareness-loop retries from
# double-sending.  Keys not listed here fall through to _DEFAULT_DEDUP_HOURS.
# Three-tier policy:
#   - Informational alerts (12-24h): suppress duplicates entirely
#   - Approval requests (4h): re-send as reminder after window
#   - Escalations (8h): re-send as reminder, less often
_DEDUP_WINDOWS: dict[str, int] = {
    "health_alert": 12,
    "sentinel_approval": 4,
    "sentinel_escalation": 8,
    "sentinel_action_approval": 4,
    "autonomous_cli_fallback": 4,
    "genesis_update": 24,
    "code_audit": 6,
    "cc_version_update": 24,
    "morning_report": 24,
    "surplus_insight": 24,
    "surplus_opportunity": 24,
    "content_review": 1,  # Short window — distinct content pieces may share topics
    # Ego questions — never dedup (same must-deliver class as cli_approval).
    # topic is content[:100], so ANY non-zero window would (a) suppress a DISTINCT
    # question sharing a 100-char prefix, and (b) deny a re-ask reminder after the
    # 2h reply timeout while the first delivery's history row is still warm.
    # Volume is bounded by the per-cycle question cap + the ego's own judgment.
    "ego_question": 0,
    "cli_approval": 0,  # Never dedup — every approval request must be delivered
    # A blocked task's owner card (autonomy/task_unblock.py). The topic is fixed
    # per task, so any window would drop the 4 h reminder or the card for a
    # later block of the same task. The card's own row (delivery_id,
    # last_sent_at) is what limits re-sends. The 4 h reminder goes out as
    # blocked_task_reminder, a type off the voice allowlist (never spoken).
    "task_unblock": 0,
    "blocked_task_reminder": 0,
    # Provisioning approvals + outcomes — same "must always deliver" class as
    # cli_approval (#143). A synchronous, user-initiated grow approval that
    # times out UNANSWERED still leaves a delivered_at row; at the 24h default
    # that row then REJECTs the retry for 24h (observed 2026-07-18, Phase-C:
    # a second provision_grow returned instantly denied). No autonomous
    # re-asker exists on this path — the only callers of grow_via_pipeline are
    # the synchronous MCP tool + dashboard route; the guardian pool-crit
    # propose path is host-side and independently ledger-damped — so 0 is safe.
    # Outcomes are distinct operational status events, like task_* below.
    "provision_approval": 0,
    "provision_outcome": 0,
    "ambient_health": 0,  # Never dedup — the monitor's state machine gates re-alerts/recovery
    # Telegram start retry (hosting/_telegram_startup.py): retry_start tells the
    # owner at most once per reason per boot and once on recovery, so a time
    # window could only drop a second boot's outage (or its recovery). By design
    # a token that stays rejected alerts once per server start.
    "telegram_start_failed": 0,
    "telegram_token_rejected": 0,
    "telegram_start_recovered": 0,
    # Call-site outage page (routing/exhaustion_notify.py): one recovery
    # message per ended outage, so no window may drop a second outage's;
    # the reminder is once a day while an outage lasts.
    "callsite_outage_recovered": 0,
    "callsite_outage_reminder": 20,
    # Approval-gate disable notices (category ALERT), from two dashboard
    # senders in routes/settings.py: _notify_gate_disabled (the gate turned off
    # in force) and _notify_gate_disabled_latent (a disable written to a file
    # the gate falls back to). Every disable of the mandatory autonomous-CLI
    # gate is a distinct security event the owner MUST see. ALERT bypasses
    # salience/quiet-hours but still runs _is_duplicate; without a 0-window this
    # fell to the 24h default and a 2nd disable within a day was silently
    # dropped. Both are sent only after a user-confirmed dashboard save (the
    # settings page or the config editor), never by an autonomous re-asker, so
    # 0 can't spam.
    "approval_gate_disabled": 0,
    # Critical-observations pages (scheduler._critical_observations_job, via
    # submit_raw with topic="Critical Observations"). Its own state machine —
    # get_unsurfaced + mark_surfaced + a 30-min in-memory guard — already
    # prevents re-alerting the SAME observation, so the 24h default here was
    # pure over-suppression: a fresh critical (incl. a gate-disable paged via
    # the MCP settings path -> write_gate_disable_alert -> this job) was dropped
    # for 24h if ANY earlier critical batch shared the fixed topic. 0 = deliver
    # every distinct batch; the job, not governance, owns de-dup here.
    # Tradeoff (accepted): 0 also drops the durable outreach_history backstop, so
    # if mark_surfaced fails AND the process restarts before the obs is surfaced,
    # that ONE critical can re-page. That is the safe direction for a CRITICAL
    # path — a rare duplicate on a persistent-DB-failure beats suppressing a real
    # critical for 24h. (A content-hash/source_id-keyed durable dedup that keeps
    # same-batch protection while letting distinct batches through is the cleaner
    # future refinement; it needs a governance change, not a window value.)
    "critical_observation": 0,
    # Stopped-background-session pages (outreach.stopped_sessions, fixed topic,
    # hourly). The per-row cc_sessions.outcome_paged_at stamp already keeps a
    # stop from paging twice; the 24h default would drop every page after the
    # first of the day.
    "stopped_background_sessions": 0,
    # Task lifecycle notifications — never dedup. Each is a distinct status
    # event for one task (topic = "Task <id>"), and every _notify call site
    # fires at most once per path. Without this they fell through to the 24h
    # default and collided on (signal_type, topic, category): a "Task completed"
    # ping was suppressed for 24h by the earlier "Proceeding" / a sibling ping.
    "task_progress": 0,
    "task_complete": 0,
    "task_alert": 0,
    "ego_notification": 12,  # Ego notifications — don't repeat same topic within 12h
    "mail_reply": 1,  # Email replies — short window to allow ack + full response
    "mail_follow_up": 24,  # Follow-up emails — one per day max per topic
    "discord_poll": 168,  # Discord polls — 7 days (matches default poll duration)
    "j9_regression_alert": 168,  # Weekly eval regressions — one alert/week max
    # Rate-limit park alerts (needs_user escalation per park-topic; propose_only
    # "ready" ping on a fixed topic) — re-remind at most twice a day.
    "rate_limit_park": 12,
}
_DEFAULT_DEDUP_HOURS = 24

# Signal types whose topic IS the message identity: two requests with different
# topics are different messages by construction. For these the topic-blind
# content-hash secondary in _is_duplicate can only drop a distinct message (a
# shared 200-char prefix is not a repeat), so it is skipped; the primary
# (signal_type, topic, category) check still collapses genuine repeats.
_TOPIC_IS_IDENTITY: frozenset[str] = frozenset(
    {
        # topic = "alert:<dedupe_key, else source>" (runtime/init/alert_drain.py).
        # A repeated failure keeps one key, so it collapses on the primary check.
        # A producer that queues with no key shares its source as the topic, so
        # its distinct alerts collide on the primary check instead; that is the
        # producer's key to fix, not this check's.
        "queued_alert",
        # topic = "Morning Report — <date>" (outreach/morning_report.py). Without
        # this, a report drafted a few seconds faster than yesterday's lands inside
        # the 24 h window and is dropped when both open with the same header.
        "morning_report",
        # topic carries a hash of the full staged company set
        # (recon/career_outreach.py), so a distinct batch has a distinct topic.
        "career_outreach_nudged",
        "peer_message",  # addressed message identity, never fuzzy body identity
        "peer_api_health",  # incident + phase is the notification identity
        # topic = "direct_session_fail:<session id>" (cc/direct_session.py
        # _notify): one owner-requested failure, never fuzzy body identity, so
        # two fast failures with the same error body both page at once.
        "direct_session_fail",
        # topic = "Builder launcher: <kind>:<move key>" (board/launcher/): one line
        # per board event, which the launcher already dedups by its own rows, so
        # two moves' alerts with one body (the same refusal) both reach the owner.
        "builder_launch",
    }
)


def content_hash(text: str) -> str:
    """SHA-256 of the first 200 characters — fuzzy content dedup key."""
    return hashlib.sha256(text[:200].encode()).hexdigest()


class GovernanceGate:
    """Deterministic pre-send governance. All checks are non-LLM."""

    def __init__(self, config: OutreachConfig, db: aiosqlite.Connection) -> None:
        self._config = config
        self._db = db

    async def check(self, request: OutreachRequest) -> GovernanceResult:
        if request.category in _BYPASS_CATEGORIES:
            # BLOCKER/ALERT bypass salience, quiet hours, engagement throttle
            # but NOT dedup — repeated identical alerts add noise, not
            # information.  The user who got "Ollama down" 2h ago knows it's
            # still down; re-sending doesn't help.  Approval requests get
            # shorter dedup windows (4h) so they act as reminders.
            if await self._is_duplicate(request):
                return GovernanceResult(
                    verdict=GovernanceVerdict.DENY,
                    reason=f"{request.category.value} suppressed (duplicate within window)",
                    checks_failed=["dedup"],
                )
            return GovernanceResult(
                verdict=GovernanceVerdict.BYPASS,
                reason=f"{request.category.value} bypasses governance (dedup passed)",
                checks_passed=["category_bypass", "dedup"],
            )

        if request.signal_type == _MORNING_REPORT_SIGNAL:
            if await self._is_duplicate(request):
                return GovernanceResult(
                    verdict=GovernanceVerdict.DENY,
                    reason="morning report already sent today",
                    checks_failed=["dedup"],
                )
            return GovernanceResult(
                verdict=GovernanceVerdict.ALLOW,
                reason="morning report allowed",
                checks_passed=["morning_report_dedup"],
            )

        # Keyed on the typed envelope, not the channel name: a caller can name the
        # "agent" channel without being a peer message (delivery refuses that one).
        if request.peer_envelope is not None:
            return await self._check_peer(request)

        passed: list[str] = []
        failed: list[str] = []

        threshold = self._config.thresholds.get(request.category.value, 0.5)
        if request.salience_score >= threshold:
            passed.append("salience")
        else:
            failed.append(f"salience: {request.salience_score:.2f} < {threshold:.2f}")

        if self._in_quiet_hours():
            failed.append("quiet_hours: currently in quiet period")
        else:
            passed.append("quiet_hours")

        if await self._is_duplicate(request):
            failed.append("dedup: similar outreach sent recently")
        else:
            passed.append("dedup")

        if await self._within_rate_limit():
            passed.append("rate_limit")
        else:
            failed.append(f"rate_limit: exceeded {self._config.max_daily}/day")

        if request.category == OutreachCategory.SURPLUS:
            if await self._surplus_available():
                passed.append("surplus_quota")
            else:
                failed.append("surplus_quota: daily surplus already sent")

        if request.category == OutreachCategory.CONTENT:
            if await self._content_available():
                passed.append("content_quota")
            else:
                failed.append(f"content_quota: daily content limit ({self._config.content_daily}) reached")

        if request.category == OutreachCategory.NOTIFICATION:
            if await self._notification_available():
                passed.append("notification_quota")
            else:
                failed.append(f"notification_quota: daily notification limit ({self._config.notification_daily}) reached")

        # Engagement throttle: reduce outreach if ignore rate is high
        # BLOCKER/ALERT/NOTIFICATION categories always exempt — notifications
        # are informational and should always deliver regardless of ignore rate.
        if request.category not in (
            OutreachCategory.BLOCKER,
            OutreachCategory.ALERT,
            OutreachCategory.NOTIFICATION,
        ):
            throttle = await self._engagement_throttle(request)
            if throttle:
                failed.append(throttle)
            else:
                passed.append("engagement_throttle")

        if failed:
            return GovernanceResult(
                verdict=GovernanceVerdict.DENY,
                reason="; ".join(failed),
                checks_passed=passed,
                checks_failed=failed,
            )
        return GovernanceResult(
            verdict=GovernanceVerdict.ALLOW,
            reason="all checks passed",
            checks_passed=passed,
        )

    def _in_quiet_hours(self) -> bool:
        """True if the local clock is inside the configured quiet window.

        A ZERO-WIDTH window (start == end) means quiet hours are DISABLED, which
        is the shipped default (``config/outreach.yaml``).

        ``ego/cadence.py::_in_quiet_hours`` has the same zero-width rule, but the
        two are NOT equivalent and an earlier version of this docstring said they
        were: ego checks an explicit ``quiet_hours_enabled`` flag FIRST
        (``cadence.py:1466``) and its zero-width rule is a fallback underneath
        that. Here the sentinel IS the off switch. A boolean would be immune to
        the overlay hazard noted in ``config/outreach.yaml``; it is deliberately
        deferred (owner ruling 2026-09-10) and tracked with the proper redesign.

        Without the early return the equal case falls into the ``start <= end``
        branch and compares a microsecond-precision ``now`` against midnight —
        effectively but not reliably never true, which is a worse kind of "off"
        than an explicit one. The one instant where it matters is midnight
        exactly, which is what ``test_midnight_is_the_instant_the_rule_actually_
        decides`` pins.

        The check lives HERE rather than in ``check()`` deliberately: both
        ``tests/test_outreach/test_governance.py`` and the autouse
        ``_disable_quiet_hours`` fixture replace this whole method, so a check one
        level up would bypass their control of it.

        A MALFORMED window disables quiet hours rather than raising. This method
        is called from ``check()`` on every send, and ``scheduler.py`` retries a
        failed drain indefinitely — so an unparseable value used to turn one typo
        into a permanent 5-minute failure loop. Nothing validates the field today
        (the settings domain has no validator and the dashboard PUTs the config
        through unchecked), and this change is what invites the owner to edit it,
        so it fails toward the safe direction: the owner still gets their
        messages, and the bad value is logged rather than swallowed silently.
        """
        raw = self._config.quiet_hours
        try:
            start = time.fromisoformat(raw.start)
            end = time.fromisoformat(raw.end)
        except (ValueError, TypeError):
            logger.warning(
                "Invalid quiet_hours window (start=%r end=%r) — treating quiet "
                "hours as DISABLED. Expected HH:MM; fix config/outreach.yaml or "
                "your local overlay.",
                raw.start, raw.end,
            )
            return False
        if start == end:
            return False
        from zoneinfo import ZoneInfo
        try:
            tz = ZoneInfo(user_timezone())
        except Exception:
            tz = UTC
        now = datetime.now(tz).time()
        if start <= end:
            return start <= now <= end
        return now >= start or now <= end

    async def is_duplicate(self, request: OutreachRequest) -> bool:
        """Check if a similar outreach was sent within the dedup window.

        Public API — used by submit_raw() for lightweight dedup on urgent paths.
        """
        return await self._is_duplicate(request)

    async def _is_duplicate(self, request: OutreachRequest) -> bool:
        window_hours = _DEDUP_WINDOWS.get(
            request.signal_type, _DEFAULT_DEDUP_HOURS
        )
        if window_hours == 0:
            return False
        window_spec = f"-{window_hours} hours"

        # Older recovery workers recorded morning reports as deferred_retry.
        # Keep those delivered rows effective if queue completion failed before
        # an upgrade; topic/category/window remain the same identity boundary.
        legacy_signal = "deferred_retry" if request.signal_type == "morning_report" else request.signal_type

        # Primary key: (signal_type, topic, category) within the window.
        # NB: wrap delivered_at in datetime(). Stored values are ISO-8601 with a
        # 'T' separator (datetime.now(UTC).isoformat()); a raw string compare
        # against SQLite's space-separated datetime('now', ?) is wrong because
        # 'T' (0x54) > ' ' (0x20), which made the window never expire within a
        # UTC day. datetime() parses both sides before comparing.
        cursor = await self._db.execute(
            "SELECT COUNT(*) FROM outreach_history "
            "WHERE signal_type IN (?, ?) AND topic = ? AND category = ? "
            "AND delivered_at IS NOT NULL "
            "AND datetime(delivered_at) >= datetime('now', ?)",
            (request.signal_type, legacy_signal, request.topic, request.category.value, window_spec),
        )
        row = await cursor.fetchone()
        if (row[0] if row else 0) > 0:
            logger.info(
                "Duplicate suppressed: signal_type=%s topic=%r (exact match within %dh)",
                request.signal_type,
                request.topic,
                window_hours,
            )
            return True

        if request.signal_type in _TOPIC_IS_IDENTITY:
            return False
        # An empty context hashes identically for every request, so a match
        # says nothing about the message (outreach recovery submits retries
        # with context="").
        if not request.context.strip():
            return False

        # Secondary: content-hash match (catches near-duplicate topics with same
        # body). Same datetime(delivered_at) normalization as the primary query.
        chash = content_hash(request.context)
        cursor = await self._db.execute(
            "SELECT COUNT(*) FROM outreach_history "
            "WHERE signal_type = ? AND category = ? AND content_hash = ? "
            "AND delivered_at IS NOT NULL "
            "AND datetime(delivered_at) >= datetime('now', ?)",
            (request.signal_type, request.category.value, chash, window_spec),
        )
        row = await cursor.fetchone()
        if (row[0] if row else 0) > 0:
            logger.info(
                "Duplicate suppressed: signal_type=%s topic=%r (content hash match within %dh)",
                request.signal_type,
                request.topic,
                window_hours,
            )
            return True

        return False

    async def _check_peer(self, request: OutreachRequest) -> GovernanceResult:
        """A message to an enrolled peer agent. Salience, quiet hours and the daily
        budgets ration the OWNER's attention, which a machine-to-machine message
        does not spend, so none of them apply. Duplicate suppression stays (the
        scheduler closes a queued retry on a ``dedup`` failure), and a per-peer
        daily cap stops a loop from flooding the peer."""
        passed: list[str] = []
        failed: list[str] = []
        if await self._is_duplicate(request):
            failed.append("dedup: similar outreach sent recently")
        else:
            passed.append("dedup")
        peer = request.peer_envelope.peer_id
        cap = self._config.agent_daily_per_peer
        sent = await self._peer_sent_today(peer)
        if sent is None:
            failed.append("peer_daily_cap: could not count today's messages to this peer")
        elif sent >= cap:
            failed.append(f"peer_daily_cap: {cap}/day to this peer reached")
        else:
            passed.append("peer_daily_cap")
        if failed:
            return GovernanceResult(
                verdict=GovernanceVerdict.DENY,
                reason="; ".join(failed),
                checks_passed=passed,
                checks_failed=failed,
            )
        return GovernanceResult(
            verdict=GovernanceVerdict.ALLOW,
            reason="peer message: dedup and per-peer cap passed",
            checks_passed=passed,
        )

    async def _peer_sent_today(self, peer: str) -> int | None:
        """Messages delivered to ``peer`` since UTC midnight, from the peer outbox
        (one row per delivered message). None when the count cannot be read: the
        cap then refuses rather than reading an unknown count as zero."""
        try:
            cursor = await self._db.execute(
                "SELECT COUNT(*) FROM peer_outbox WHERE peer_id = ? AND created_at >= date('now')",
                (peer,),
            )
            row = await cursor.fetchone()
        except aiosqlite.Error:
            logger.warning("peer outbox count unavailable for %s", peer, exc_info=True)
            return None
        return row[0] if row else 0

    async def _within_rate_limit(self) -> bool:
        # Peer (agent-channel) deliveries spend no owner attention: they have
        # their own per-peer cap and never consume the owner's daily budget.
        cursor = await self._db.execute(
            "SELECT COUNT(*) FROM outreach_history "
            "WHERE delivered_at IS NOT NULL "
            "AND category NOT IN ('blocker', 'alert') "
            "AND channel IS NOT 'agent' "
            "AND delivered_at >= date('now')",
        )
        row = await cursor.fetchone()
        return (row[0] if row else 0) < self._config.max_daily

    async def _surplus_available(self) -> bool:
        cursor = await self._db.execute(
            "SELECT COUNT(*) FROM outreach_history "
            "WHERE category = 'surplus' AND delivered_at IS NOT NULL "
            "AND delivered_at >= date('now')",
        )
        row = await cursor.fetchone()
        return (row[0] if row else 0) < self._config.surplus_daily

    async def _content_available(self) -> bool:
        cursor = await self._db.execute(
            "SELECT COUNT(*) FROM outreach_history "
            "WHERE category = 'content' AND delivered_at IS NOT NULL "
            "AND delivered_at >= date('now')",
        )
        row = await cursor.fetchone()
        return (row[0] if row else 0) < self._config.content_daily

    async def _notification_available(self) -> bool:
        cursor = await self._db.execute(
            "SELECT COUNT(*) FROM outreach_history "
            "WHERE category = 'notification' AND delivered_at IS NOT NULL "
            "AND channel IS NOT 'agent' "
            "AND delivered_at >= date('now')",
        )
        row = await cursor.fetchone()
        return (row[0] if row else 0) < self._config.notification_daily

    async def _engagement_throttle(self, request) -> str | None:
        """Check if low engagement rate should throttle outreach.

        Returns an error string if throttled, None if allowed.
        Thresholds: >80% ignore with >=5 samples → deny surplus/digest.
        """
        try:
            from genesis.db.crud.outreach import get_engagement_stats
            stats = await get_engagement_stats(self._db, days=7)
        except Exception:
            return None  # Can't check → don't throttle

        total = stats["total"]
        if total < 5:
            return None  # Not enough data to throttle

        ignored = stats["ignored"]
        ignore_rate = ignored / total

        if ignore_rate > 0.9 and request.category.value in ("surplus", "digest"):
            return f"engagement_throttle: {ignore_rate:.0%} ignore rate (>{total} messages) — surplus blocked"

        if ignore_rate > 0.8:
            # Double the salience threshold for non-critical categories
            threshold = self._config.thresholds.get(request.category.value, 0.5)
            boosted = min(threshold * 2, 1.0)
            if request.salience_score < boosted:
                return (
                    f"engagement_throttle: {ignore_rate:.0%} ignore rate — "
                    f"salience {request.salience_score:.2f} below boosted threshold {boosted:.2f}"
                )

        return None
