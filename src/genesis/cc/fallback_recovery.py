"""Account-wide CC fallback recovery — shared across every home-success path.

When Claude is rate-limited account-wide, conversation turns fail over to a
roster peer and ``fallback_state`` records the degraded condition. Recovery
(Claude is back) CANNOT be inferred from the resilience state machine or the CC
budget tracker — both track Genesis's *self-imposed* throttle (session-spawn
rate) and latched invoker errors, NOT Anthropic's real rate-limit state. The
only proof the home model is back is a home-model call that actually succeeds.

So every home-model success funnels through :func:`note_home_recovery`:
- foreground conversation turns (``conversation._maybe_clear_fallback``),
- background DirectSession runs (``direct_session`` success path),
- the slow safety probe for a totally-idle system
  (``resilience.cc_fallback_probe``).

All functions here are fire-and-forget and never raise — they sit on success
paths that must not be broken by recovery bookkeeping.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

# One fixed phrase per cause word, so a notice reads the same wherever it is sent.
_CAUSE_PHRASES = {
    "rate_limit": "is rate-limited",
    "overloaded": "is overloaded",
    "quota": "is out of quota",
    "credit": "is out of credit",
    "unknown": "is unavailable",
}


def refusal_cause(exc: BaseException | None) -> str:
    """The cause word for the exception that refused the home provider (#5286)."""
    from genesis.cc import peer_availability
    from genesis.cc.exceptions import (
        CCOverloadedError,
        CCProcessError,
        CCQuotaExhaustedError,
        CCRateLimitError,
    )

    # Overloaded first: it subclasses CCRateLimitError, and capacity is not quota.
    if isinstance(exc, CCOverloadedError):
        return "overloaded"
    if isinstance(exc, CCRateLimitError):
        return "rate_limit"
    if isinstance(exc, CCQuotaExhaustedError):
        return "quota"
    if isinstance(exc, CCProcessError) and peer_availability.is_provider_refusal(exc):
        return "credit"
    return "unknown"


def refusal_detail(exc: BaseException | None) -> dict:
    """Cause word, limit kind and reset time (ISO-8601 UTC, or None). Never raises.

    The reset comes from the provider's own signal: a plain CCProcessError carries
    no ``raw_event``/``raw_text``, so they are read with ``getattr``.
    """
    detail = {"cause": "unknown", "limit_kind": "unknown", "reset_at": None}
    try:
        from genesis.cc.rate_limit_reset import parse_reset

        detail["cause"] = refusal_cause(exc)
        kind, reset = parse_reset(
            raw_event=getattr(exc, "raw_event", None),
            raw_text=getattr(exc, "raw_text", None),
            now=datetime.now(UTC),
        )
        detail["limit_kind"] = kind
        if reset is not None:
            detail["reset_at"] = reset.astimezone(UTC).isoformat()
    except Exception:
        logger.debug("fallback cause classification failed", exc_info=True)
    return detail


def cause_phrase(cause: str) -> str:
    """The fixed phrase a notice uses for a cause word."""
    return _CAUSE_PHRASES.get(cause, _CAUSE_PHRASES["unknown"])


def reset_suffix(reset_at: str | None) -> str:
    """`` (resets around 3:00 PM EST)`` in the user's timezone, or "" without a reset."""
    if not reset_at:
        return ""
    try:
        from zoneinfo import ZoneInfo

        from genesis.cc.rate_limit_park import _fmt_reset  # the park notice's own format
        from genesis.env import user_timezone

        local = datetime.fromisoformat(reset_at).astimezone(ZoneInfo(user_timezone()))
        shown = _fmt_reset(local)
        # A weekly reset can be days away: name the day unless it is today.
        day = "" if local.date() == datetime.now(local.tzinfo).date() else local.strftime(" %a")
        return f" (resets{day}{shown})" if shown else ""
    except Exception:
        logger.debug("fallback reset formatting failed", exc_info=True)
        return ""


async def _emit(severity_name: str, event_type: str, message: str, **details) -> None:
    """Emit one providers event through the runtime's bus, if there is one. Never raises."""
    try:
        from genesis.runtime import GenesisRuntime

        # peek(), never instance(): observability must not construct a runtime.
        bus = getattr(GenesisRuntime.peek(), "_event_bus", None)
        if bus is None:
            return
        from genesis.observability.types import Severity, Subsystem

        await bus.emit(Subsystem.PROVIDERS, Severity[severity_name], event_type, message, **details)
    except Exception:
        logger.debug("%s event emit failed", event_type, exc_info=True)


async def note_fallback_entered(home: str, peer: str, detail: dict) -> None:
    """Record, durably, that work moved to a peer and why (``cc.fallback_entered``)."""
    cause = detail.get("cause") or "unknown"
    await _emit(
        "WARNING",
        "cc.fallback_entered",
        f"CC fell back from {home} to {peer}: {home} {cause_phrase(cause)}",
        home=home,
        peer=peer,
        cause=cause,
        limit_kind=detail.get("limit_kind") or "unknown",
        reset_at=detail.get("reset_at"),
    )


async def _note_fallback_recovered(cleared) -> None:
    """Record the end of a fallback (``cc.fallback_recovered``). Never raises.

    The cause is the LATEST one recorded: ``fallback_state.enter`` refreshes the
    reason while the outage lasts.
    """
    try:
        since = datetime.fromisoformat(cleared.since)
        duration_s: int | None = max(0, int((datetime.now(UTC) - since).total_seconds()))
    except (TypeError, ValueError):
        duration_s = None
    await _emit(
        "INFO",
        "cc.fallback_recovered",
        f"CC returned to {cleared.original} from {cleared.fallback}",
        home=cleared.original,
        peer=cleared.fallback,
        cause=cleared.reason or "unknown",
        duration_s=duration_s,
    )


async def fire_fallback_alert(*, topic: str, context: str) -> None:
    """Fire-and-forget CC-fallback ALERT via the outreach pipeline.

    Reaches the pipeline through the runtime singleton (call sites here hold no
    outreach ref). No-ops cleanly when the runtime/pipeline is absent (tests,
    early startup). Never raises.
    """
    try:
        from genesis.runtime import GenesisRuntime

        pipeline = getattr(GenesisRuntime.instance(), "_outreach_pipeline", None)
        if pipeline is None:
            return
        from genesis.outreach.types import OutreachCategory, OutreachRequest

        await pipeline.submit(
            OutreachRequest(
                category=OutreachCategory.ALERT,
                topic=topic,
                context=context,
                salience_score=0.9,
                verbatim=True,  # pre-composed recovery alert — never reword
            )
        )
    except Exception:
        logger.debug("fallback ALERT dispatch failed", exc_info=True)


async def note_home_recovery(*, invoker=None) -> bool:
    """Clear account-wide fallback after a confirmed home-model success.

    Idempotent: ``fallback_state.clear()`` only transitions active→inactive once,
    so the recovery ALERT fires exactly once per outage no matter how many home
    successes race in. Returns True only on that transition. Never raises.

    Note: this clears only the ACCOUNT-WIDE flag. The per-conversation sticky peer
    session (``cc_sessions.metadata.fallback_session``) is foreground-specific and
    is cleared by ``conversation._maybe_clear_fallback`` around this call.
    """
    try:
        from genesis.cc import fallback_state

        # Supplying an invoker requires proof that the current home is ready.
        # Retiring the flag first would disable the worker that clears its latch.
        if invoker is not None:
            await invoker._notify_status_change(None)
        cleared = fallback_state.clear()
        if cleared is not None:
            await fire_fallback_alert(
                topic="cc_fallback_recovery",
                context=(
                    "<b>CC recovered</b>\n\nThe home model is back — replies are "
                    "running on it again."
                ),
            )
            await _note_fallback_recovered(cleared)
            return True
    except Exception:
        logger.warning("fallback recovery handling failed", exc_info=True)
    return False
