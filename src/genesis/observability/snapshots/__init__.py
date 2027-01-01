"""Snapshot functions for HealthDataService.

Each function takes explicit dependencies as parameters and returns a dict.
Used by HealthDataService.snapshot() to build the unified health response.
"""

from __future__ import annotations

from genesis.observability.snapshots.api_keys import api_key_health, validate_api_keys
from genesis.observability.snapshots.awareness import awareness
from genesis.observability.snapshots.call_sites import call_sites
from genesis.observability.snapshots.cc_sessions import cc_sessions
from genesis.observability.snapshots.conversation import conversation_activity
from genesis.observability.snapshots.cost import cost
from genesis.observability.snapshots.db_write_events import db_write_events
from genesis.observability.snapshots.deploy_health import deploy_health
from genesis.observability.snapshots.eval_staleness import eval_staleness
from genesis.observability.snapshots.infrastructure import (
    infrastructure,
    resilience_state,
    resilience_state_detail,
)
from genesis.observability.snapshots.memory_health import memory_health
from genesis.observability.snapshots.outreach import outreach_stats
from genesis.observability.snapshots.proactive_memory import proactive_memory_metrics
from genesis.observability.snapshots.provider_activity import provider_activity
from genesis.observability.snapshots.queues import queues
from genesis.observability.snapshots.reflex import reflex
from genesis.observability.snapshots.services import mcp_status, services, services_async
from genesis.observability.snapshots.surplus import surplus_status

__all__ = [
    "api_key_health",
    "awareness",
    "call_sites",
    "cc_sessions",
    "conversation_activity",
    "cost",
    "db_write_events",
    "deploy_health",
    "eval_staleness",
    "infrastructure",
    "mcp_status",
    "memory_health",
    "outreach_stats",
    "proactive_memory_metrics",
    "provider_activity",
    "queues",
    "reflex",
    "resilience_state",
    "resilience_state_detail",
    "services",
    "services_async",
    "surplus_status",
    "validate_api_keys",
]
