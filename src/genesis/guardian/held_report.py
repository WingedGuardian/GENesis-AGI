"""Report a Guardian question or Deny held while Genesis's server runs.

A Guardian approval question persists across Guardian checks, and the owner's
Deny holds for the outage. Both are right while Genesis is down; the Guardian
then re-asks the owner every 4 h itself. This runs inside Genesis's server (the
container watchdog), so a hold it sees for over 6 h means a Guardian signal
still fails while the server runs: either a real partial failure or the
Guardian misjudging Genesis. The owner is told once per hold, with the signals
and the fix for that case. A question is stood down by a Guardian pause, which
a Genesis session runs on the owner's word. A Deny is not lifted by a pause, so
the Sentinel is asked to find out why the signals fail.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

#: Held this long while the server runs: report (owner ruling 2026-12-14).
HELD_REPORT_AFTER_S = 6 * 3600
#: Status is read about every 10 minutes. The margin keeps a 5-minute awareness
#: tick that lands a little early from skipping a whole interval.
HELD_CHECK_INTERVAL_S = 600 - 30
#: The open_gate stages that are a question waiting for the owner.
QUESTION_STAGES = ("gate1", "gate2")


def holds_incident(status: dict) -> bool:
    """True while the Guardian keeps confirmed_dead on purpose: an approval
    record is open (any stage), or the owner's Deny covers this outage.
    Mirrors the Guardian's own predicate (state_machine gate_holds_incident)."""
    denied = status.get("denied_incident")
    return bool(status.get("open_gate")) or bool(
        denied and denied == status.get("first_failure_at")
    )


def _parse(when: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(when))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def local_time(when: datetime) -> str:
    """``when`` in the owner's timezone, e.g. "Dec 14 07:05 EST"."""
    try:
        from zoneinfo import ZoneInfo

        from genesis.env import user_timezone

        return when.astimezone(ZoneInfo(user_timezone())).strftime("%b %d %H:%M %Z")
    except Exception:
        return when.astimezone(UTC).strftime("%b %d %H:%M UTC")


def _names(values: object) -> str:
    if not isinstance(values, list | tuple):
        return "unknown"
    return ", ".join(str(v) for v in values) or "unknown"


class HeldReporter:
    """Reads Guardian status on its own interval and reports each hold once.

    ``alert(topic=, context=, source_id=)`` returns True once the message was
    handed to outreach; a failed hand-off is retried at the next interval.
    A held Deny's Sentinel investigation is tracked apart from its message: a
    Sentinel that refuses it (busy, blocked) or fails is asked again at the next
    interval, with one request in flight at a time and no second message to the
    owner. A request parked for the owner's approval counts as accepted.
    State is in memory: a server restart may report a still-held hold again,
    which outreach's 24 h dedup drops (same topic).
    """

    def __init__(
        self,
        remote: Any,
        alert: Callable[..., Awaitable[bool]],
        sentinel: Callable[[], Any],
    ) -> None:
        self._remote = remote
        self._alert = alert
        self._sentinel = sentinel
        self.reported_key: tuple[str, str] | None = None
        self.investigated_key: tuple[str, str] | None = None
        self._investigation: asyncio.Task | None = None
        self.last_check: datetime | None = None

    async def check(self) -> None:
        now = datetime.now(UTC)
        if self.last_check is not None and (
            (now - self.last_check).total_seconds() < HELD_CHECK_INTERVAL_S
        ):
            return
        self.last_check = now
        try:
            status = await self._remote.status()
        except Exception:
            logger.warning("Could not read Guardian status for the held check", exc_info=True)
            return
        if not isinstance(status, dict) or not holds_incident(status):
            return
        outage = status.get("first_failure_at")
        started = _parse(outage)
        if started is None:
            logger.debug("Held Guardian outage has no readable start: %r", outage)
            return
        gate = status.get("open_gate")
        if gate:
            if not isinstance(gate, dict) or gate.get("stage") not in QUESTION_STAGES:
                return  # diagnosing / executing, or a record the Guardian drops
            kind = "question"
            since = _parse(gate.get("sent_at")) or started
            failing = _names(gate.get("failing"))
        else:
            kind = "deny"
            since = started
            failing = _names(status.get("denied_signals"))
        held_s = (now - since).total_seconds()
        key = (kind, str(outage))
        if held_s < HELD_REPORT_AFTER_S:
            return
        hours = int(held_s // 3600)
        if key == self.reported_key:
            if kind == "deny":
                self._investigate(key, failing, status)
            return
        # The outage start names the hold in the topic and the first words of
        # the message: outreach's 24 h dedup then drops a repeat of the same
        # hold but never a different outage's report.
        when = local_time(started)
        if kind == "question":
            sent = await self._alert(
                topic=f"Guardian question held while Genesis runs (outage since {when})",
                context=(
                    f"⚠️ Outage since {when}: the host Guardian has held an approval "
                    f"question for {hours} h while Genesis's server is running. It still "
                    f"sees these signals failing: {failing}. If Genesis is fine, ask "
                    "Genesis to pause the Guardian: a pause stands the question down, "
                    "and the Guardian asks again only if the problem is still there."
                ),
                source_id=f"guardian:held_question:{outage}",
            )
        else:
            sentinel = self._sentinel()
            next_step = (
                "The Sentinel has been asked to find out why (its approval request follows)."
                if sentinel is not None
                else "The Sentinel is not running; it will be asked once it is."
            )
            sent = await self._alert(
                topic=f"Guardian Deny held while Genesis runs (outage since {when})",
                context=(
                    f"⚠️ Outage since {when}: your Deny has held the host Guardian back "
                    f"for {hours} h while Genesis's server is running. The Guardian "
                    f"still sees these signals failing: {failing}. A pause does not "
                    f"lift a Deny. {next_step}"
                ),
                source_id=f"guardian:held_deny:{outage}",
            )
            if sent:
                self._investigate(key, failing, status)
        if sent:
            self.reported_key = key

    def _investigate(self, key: tuple[str, str], failing: str, status: dict) -> None:
        """Ask the Sentinel to investigate a held Deny, once it accepts."""
        if key == self.investigated_key:
            return
        if self._investigation is not None and not self._investigation.done():
            return
        sentinel = self._sentinel()
        if sentinel is None:
            return
        from genesis.util.tasks import tracked_task

        self._investigation = tracked_task(
            self._dispatch(sentinel, key, failing, status),
            name="guardian-deny-held",
        )

    async def _dispatch(
        self, sentinel: Any, key: tuple[str, str], failing: str, status: dict
    ) -> None:
        result = await sentinel.escalate_direct(
            trigger_source="guardian_deny_held",
            tier=1,
            # Fixed per outage (no hour count), so an ask after a restart finds
            # the approval row this hold already has instead of opening another.
            reason=(
                f"The owner's Deny has held the Guardian since {status.get('first_failure_at')} "
                f"while Genesis's server runs; Guardian signals failing: {failing}"
            ),
            context={
                "first_failure_at": status.get("first_failure_at"),
                "denied_signals": status.get("denied_signals"),
                "current_state": status.get("current_state"),
            },
        )
        # A request parked for the owner's approval is accepted: asking again
        # would open a second approval for the same investigation.
        if getattr(result, "dispatched", False) or getattr(result, "parked", False):
            self.investigated_key = key
        else:
            logger.info(
                "Sentinel did not take the held-Deny investigation (%s); asking again next interval",
                getattr(result, "reason", "no reason given"),
            )
