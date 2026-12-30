"""Composite resilience state machine — 6 independent axes with flapping protection."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import IntEnum

from genesis.routing.types import DegradationLevel

logger = logging.getLogger(__name__)


# ── Axis enums (ordered worst → best for comparison) ─────────────────────────

class CloudStatus(IntEnum):
    """Cloud LLM provider availability. Lower value = worse."""
    OFFLINE = 0
    ESSENTIAL = 1
    REDUCED = 2
    FALLBACK = 3
    NORMAL = 4


class MemoryStatus(IntEnum):
    """Memory subsystem availability."""
    DOWN = 0
    WRITE_QUEUED = 1
    FTS_ONLY = 2
    NORMAL = 3


class EmbeddingStatus(IntEnum):
    """Embedding provider availability."""
    UNAVAILABLE = 0
    QUEUED = 1
    NORMAL = 2


class CCStatus(IntEnum):
    """Claude Code session availability."""
    UNAVAILABLE = 0
    RATE_LIMITED = 1
    THROTTLED = 2
    NORMAL = 3


class TmpPressureStatus(IntEnum):
    """CC temp pressure from the watchgod's ``cc_tmp`` tier (green/yellow/orange/red).

    Since watchgod v2 that tier is the FREE-SPACE ("floor") tier of the
    filesystem cc-tmp lives on — the smaller of statvfs and its btrfs quota —
    not a budget. Time-to-full is deliberately NOT in it: an ordinary large
    download projecting "full in an hour" must not shed call sites.
    Thresholds (scripts/lib/disk_guardian.sh, overridable in watchgod.conf)
    are fractions of free space, the RED one floored at 3 GiB on big disks.
    """
    CRITICAL = 0   # Red:    free < max(3 %, 3 GiB), capped at 3/4 of the Orange line
    HIGH = 1       # Orange: free < 8 %
    MODERATE = 2   # Yellow: free < 15 %
    NORMAL = 3     # Green


class NetworkStatus(IntEnum):
    """Internet connectivity as observed by the NetworkSentinel. Lower = worse.

    Distinct from CloudStatus: cloud is a *symptom* (circuit-breaker-derived
    from provider call outcomes), network is the *cause* (direct DNS+TCP probe
    of the open internet). DEGRADED = reachable but impaired (slow/partial —
    still working); OFFLINE = no connectivity confirmed across probe anchors.
    """
    OFFLINE = 0
    DEGRADED = 1
    NORMAL = 2


# ── Transition record ────────────────────────────────────────────────────────

@dataclass(frozen=True)
class StateTransition:
    """Record of a single axis state change."""
    axis: str
    old_value: str
    new_value: str
    timestamp: str  # ISO datetime
    suppressed: bool = False  # True if flapping protection blocked this


# ── Resilience state snapshot ─────────────────────────────────────────────────

@dataclass
class ResilienceState:
    """Current composite resilience state across all axes."""
    cloud: CloudStatus = CloudStatus.NORMAL
    memory: MemoryStatus = MemoryStatus.NORMAL
    embedding: EmbeddingStatus = EmbeddingStatus.NORMAL
    cc: CCStatus = CCStatus.NORMAL
    tmp_pressure: TmpPressureStatus = TmpPressureStatus.NORMAL
    network: NetworkStatus = NetworkStatus.NORMAL
    timestamp: str = ""
    # Bounded append-only observability log (never read by routing). Capped so a
    # long-lived server can't grow it without limit; flap detection uses a
    # separate per-axis window (`_FlapState.transition_times`), not this deque.
    transitions: deque[StateTransition] = field(default_factory=lambda: deque(maxlen=200))

    def to_legacy_degradation_level(self) -> DegradationLevel:
        """Map composite state to single DegradationLevel for backward compat."""
        # Start with cloud-based level
        cloud_map = {
            CloudStatus.NORMAL: DegradationLevel.NORMAL,
            CloudStatus.FALLBACK: DegradationLevel.FALLBACK,
            CloudStatus.REDUCED: DegradationLevel.REDUCED,
            CloudStatus.ESSENTIAL: DegradationLevel.ESSENTIAL,
            CloudStatus.OFFLINE: DegradationLevel.ESSENTIAL,
        }
        level = cloud_map[self.cloud]

        # Memory impairment overrides if worse
        if self.memory in (MemoryStatus.FTS_ONLY, MemoryStatus.WRITE_QUEUED, MemoryStatus.DOWN) and level < DegradationLevel.MEMORY_IMPAIRED:
            level = DegradationLevel.MEMORY_IMPAIRED

        # Embedding unavailability overrides if worse
        if self.embedding in (EmbeddingStatus.QUEUED, EmbeddingStatus.UNAVAILABLE) and level < DegradationLevel.LOCAL_COMPUTE_DOWN:
            level = DegradationLevel.LOCAL_COMPUTE_DOWN

        # Tmp pressure — CRITICAL maps to L3, HIGH to L2, MODERATE to L1
        if self.tmp_pressure == TmpPressureStatus.CRITICAL and level < DegradationLevel.ESSENTIAL:
            level = DegradationLevel.ESSENTIAL
        elif self.tmp_pressure == TmpPressureStatus.HIGH and level < DegradationLevel.REDUCED:
            level = DegradationLevel.REDUCED
        elif self.tmp_pressure == TmpPressureStatus.MODERATE and level < DegradationLevel.FALLBACK:
            level = DegradationLevel.FALLBACK

        # Network axis is DELIBERATELY excluded from the legacy level in PR-2.
        # Feeding OFFLINE→ESSENTIAL here would activate ungated call-site
        # shedding (via DegradationTracker, wired in PR-1) from a brand-new,
        # unsoaked connectivity detector. Shedding is deferred to PR-3, gated
        # by the parking_mode lever with LAN-aware classification. The network
        # axis still drives watchdog forgiveness + is_any_degraded in PR-2.
        return level


# ── Flapping tracker (per-axis) ──────────────────────────────────────────────

_FLAP_WINDOW = timedelta(minutes=15)
_FLAP_THRESHOLD = 3
_STABILIZE_DURATION = timedelta(minutes=10)


@dataclass
class _AxisFlap:
    """Tracks flapping for one axis."""
    transition_times: list[datetime] = field(default_factory=list)
    stabilize_until: datetime | None = None
    held_state: int | None = None  # The worse state being held


# ── State machine ────────────────────────────────────────────────────────────

class ResilienceStateMachine:
    """Manages composite resilience state with flapping protection."""

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or (lambda: datetime.now(UTC))
        self._state = ResilienceState(timestamp=self._clock().isoformat())
        self._flap: dict[str, _AxisFlap] = {
            "cloud": _AxisFlap(),
            "memory": _AxisFlap(),
            "embedding": _AxisFlap(),
            "cc": _AxisFlap(),
            "tmp_pressure": _AxisFlap(),
            # Registered even though update_network opts out of flap protection:
            # _update() does `self._flap[axis]` unconditionally before the
            # protection check, so a missing entry would KeyError.
            "network": _AxisFlap(),
        }

    @property
    def current(self) -> ResilienceState:
        return self._state

    def is_any_degraded(self, *, include_tmp_pressure: bool = True) -> bool:
        """Return True if any axis is below NORMAL.

        Pass ``include_tmp_pressure=False`` to ignore cc-tmp pressure — useful for
        gating work that cc-tmp pressure does not actually impair (e.g. recovery
        re-dispatch into Qdrant / LLM providers).
        """
        degraded = (
            self._state.cloud != CloudStatus.NORMAL
            or self._state.memory != MemoryStatus.NORMAL
            or self._state.embedding != EmbeddingStatus.NORMAL
            or self._state.cc != CCStatus.NORMAL
            # Network counts ONLY at OFFLINE, never DEGRADED: a slow-but-working
            # network must not pause queue draining (recovery.py re-dispatch),
            # but a confirmed-dead network should — re-dispatching into it just
            # burns retries. In the BASE expression (not the tmp_pressure
            # branch) because the sole consumer passes include_tmp_pressure=False.
            or self._state.network == NetworkStatus.OFFLINE
        )
        if include_tmp_pressure:
            degraded = degraded or self._state.tmp_pressure != TmpPressureStatus.NORMAL
        return degraded

    def update_cloud(self, status: CloudStatus) -> list[StateTransition]:
        return self._update("cloud", status)

    def update_memory(self, status: MemoryStatus) -> list[StateTransition]:
        return self._update("memory", status)

    def update_embedding(self, status: EmbeddingStatus) -> list[StateTransition]:
        return self._update("embedding", status)

    def update_cc(self, status: CCStatus) -> list[StateTransition]:
        # CC rate limits are transient API events, not cascading provider
        # failures. Flapping protection was designed for cloud/memory/embedding
        # where genuine instability needs a stabilization hold. Applied to CC,
        # it turns normal 429-recover-429-recover API behavior into a 10-minute
        # lockout that latches RATE_LIMITED and blocks the display + emitters
        # from honestly reporting recovery. Opt out. (See Part 9a in
        # .claude/plans/fluttering-humming-bentley.md for the false-alarm
        # incident that motivated this.)
        return self._update("cc", status, apply_flapping_protection=False)

    def update_tmp_pressure(self, status: TmpPressureStatus) -> list[StateTransition]:
        return self._update("tmp_pressure", status)

    def update_network(self, status: NetworkStatus) -> list[StateTransition]:
        # The NetworkSentinel owns its OWN asymmetric hysteresis (fast to
        # declare OFFLINE, slow to clear). The generic per-axis flap protection
        # is symmetric and HOLDS THE WORSE STATE for 10min on 3 flips — applied
        # here it would latch OFFLINE for 10min past a real recovery, fighting
        # the sentinel's fast OFFLINE→DEGRADED path AND holding is_any_degraded
        # true (pausing the embedding drain) + suppressing watchdog restarts long after
        # the network is back. Opt out — the sentinel's hysteresis IS the flap
        # damping. (Same rationale as update_cc above.)
        return self._update("network", status, apply_flapping_protection=False)

    def _update(
        self,
        axis: str,
        new_status: int,
        *,
        apply_flapping_protection: bool = True,
    ) -> list[StateTransition]:
        """Update a single axis, applying flapping protection.

        When ``apply_flapping_protection=False`` the stabilization window and
        flap-detection threshold are bypassed: transitions apply unconditionally
        and are never marked suppressed. Used for axes whose "failures" are
        transient by design (e.g., CC API rate limits).
        """
        now = self._clock()
        old_status = getattr(self._state, axis)

        if old_status == new_status:
            return []

        flap = self._flap[axis]

        if apply_flapping_protection:
            # Check if we're in stabilization period
            if flap.stabilize_until is not None and now < flap.stabilize_until:
                # During stabilization: only allow transitions to WORSE states
                if new_status > old_status:  # Higher value = better
                    transition = StateTransition(
                        axis=axis,
                        old_value=old_status.name,
                        new_value=type(old_status)(new_status).name,
                        timestamp=now.isoformat(),
                        suppressed=True,
                    )
                    self._state.transitions.append(transition)
                    logger.debug(
                        "Flapping protection: suppressed %s %s→%s (stabilizing until %s)",
                        axis, old_status.name, type(old_status)(new_status).name,
                        flap.stabilize_until.isoformat(),
                    )
                    return [transition]
                # Worse state during stabilization — accept and extend
                flap.stabilize_until = now + _STABILIZE_DURATION
            else:
                # Not in stabilization — clear expired state
                if flap.stabilize_until is not None:
                    flap.stabilize_until = None
                    flap.held_state = None
                    flap.transition_times.clear()

            # Record transition time for flap detection
            cutoff = now - _FLAP_WINDOW
            flap.transition_times = [t for t in flap.transition_times if t > cutoff]
            flap.transition_times.append(now)

            # Check if flapping threshold exceeded
            if len(flap.transition_times) > _FLAP_THRESHOLD:
                # Enter stabilization: hold current (worse) state
                worse = min(old_status, new_status)  # Lower value = worse
                flap.stabilize_until = now + _STABILIZE_DURATION
                flap.held_state = worse
                new_status = type(old_status)(worse)
                logger.warning(
                    "Flapping detected on %s (%d transitions in 15min), "
                    "holding %s for 10min stabilization",
                    axis, len(flap.transition_times), type(old_status)(worse).name,
                )

        # Apply the transition
        transition = StateTransition(
            axis=axis,
            old_value=old_status.name,
            new_value=type(old_status)(new_status).name,
            timestamp=now.isoformat(),
            suppressed=False,
        )

        setattr(self._state, axis, type(old_status)(new_status))
        self._state.timestamp = now.isoformat()
        self._state.transitions.append(transition)

        logger.info(
            "Resilience state: %s %s → %s",
            axis, old_status.name, type(old_status)(new_status).name,
        )

        return [transition]
