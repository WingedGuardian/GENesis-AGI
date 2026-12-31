"""health-mcp package — system health monitoring.

Provides health_status, health_errors, health_alerts, and related tools
backed by the shared HealthDataService.

Implementation logic is in _impl_* functions (testable without FastMCP).

Module state is defined at the top so that submodules can access it via
``from genesis.mcp.health_mcp import _service`` inside implementation
functions (late import pattern).  Submodule imports are intentionally
placed after state definitions to avoid circular import deadlocks; the
``# noqa: E402`` comments suppress the lint warning for this deliberate
pattern.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from fastmcp import FastMCP

if TYPE_CHECKING:
    from genesis.mcp.standalone_health import StandaloneHealthDataService
    from genesis.observability.health_data import HealthDataService

logger = logging.getLogger(__name__)

mcp = FastMCP("genesis-health")

_service: HealthDataService | StandaloneHealthDataService | None = None
_event_bus: object | None = None
_activity_tracker: object | None = None
_job_retry_registry: object | None = None

_alert_history: dict[str, str] = {}


def init_health_mcp(
    service: HealthDataService | StandaloneHealthDataService,
    *,
    event_bus: object | None = None,
    activity_tracker: object | None = None,
    job_retry_registry: object | None = None,
) -> None:
    from genesis.db.request_database import RequestDatabase
    from genesis.mcp.standalone_health import StandaloneHealthDataService

    if isinstance(getattr(service, "_db", None), RequestDatabase) and not isinstance(
        service, StandaloneHealthDataService,
    ):
        raise ValueError(
            "Request-owned health requires StandaloneHealthDataService; "
            "runtime snapshot sharing is unsupported"
        )

    global _service, _event_bus, _activity_tracker, _job_retry_registry
    _service = service
    _event_bus = event_bus
    _activity_tracker = activity_tracker
    _job_retry_registry = job_retry_registry

    from genesis.observability.mcp_middleware import install_instrumentation

    install_instrumentation(mcp, activity_tracker, "health", getattr(service, "_db", None))

    logger.info("Health MCP wired to HealthDataService")


from genesis.mcp.health import (  # noqa: E402
    bench_status,  # noqa: F401
    immunity_status,  # noqa: F401
    loop_closure_status,  # noqa: F401
)
from genesis.mcp.health import board_tools as _board_tools  # noqa: E402, F401
from genesis.mcp.health import browser as _browser  # noqa: E402
from genesis.mcp.health import build_lane_status as _build_lane_status  # noqa: E402, F401
from genesis.mcp.health import calibration_status as _calibration_status  # noqa: E402, F401
from genesis.mcp.health import campaign_tools as _campaign_tools  # noqa: E402, F401
from genesis.mcp.health import codebase as _codebase  # noqa: E402
from genesis.mcp.health import cognitive_ledger_tools as _cognitive_ledger_tools  # noqa: E402, F401
from genesis.mcp.health import contributor_issue as _contributor_issue  # noqa: E402, F401
from genesis.mcp.health import db_schema as _db_schema  # noqa: E402
from genesis.mcp.health import deliberation_tools as _deliberation_tools  # noqa: E402
from genesis.mcp.health import direct_session_tools as _direct_session_tools  # noqa: E402
from genesis.mcp.health import edge_transcripts as _edge_transcripts  # noqa: E402, F401
from genesis.mcp.health import ego_calibration as _ego_calibration  # noqa: E402, F401
from genesis.mcp.health import ego_tools as _ego_tools  # noqa: E402
from genesis.mcp.health import errors as _errors  # noqa: E402
from genesis.mcp.health import evo_run as _evo_run  # noqa: E402, F401
from genesis.mcp.health import experiment_run as _experiment_run  # noqa: E402, F401
from genesis.mcp.health import experiment_status as _experiment_status  # noqa: E402, F401
from genesis.mcp.health import follow_up_tools as _follow_up_tools  # noqa: E402
from genesis.mcp.health import inbox_digest as _inbox_digest  # noqa: E402
from genesis.mcp.health import infrastructure_profile as _infrastructure_profile  # noqa: E402, F401
from genesis.mcp.health import j9_eval as _j9_eval  # noqa: E402, F401
from genesis.mcp.health import manifest as _manifest  # noqa: E402
from genesis.mcp.health import module_ops as _module_ops  # noqa: E402
from genesis.mcp.health import open_question_tools as _open_question_tools  # noqa: E402, F401
from genesis.mcp.health import provider as _provider  # noqa: E402
from genesis.mcp.health import reflex_resolve as _reflex_resolve  # noqa: E402, F401
from genesis.mcp.health import reflex_status as _reflex_status  # noqa: E402, F401
from genesis.mcp.health import session_charter_tools as _session_charter_tools  # noqa: E402
from genesis.mcp.health import session_control as _session_control  # noqa: E402
from genesis.mcp.health import settings as _settings  # noqa: E402
from genesis.mcp.health import skill_replay_run as _skill_replay_run  # noqa: E402, F401
from genesis.mcp.health import skill_usage_status as _skill_usage_status  # noqa: E402, F401
from genesis.mcp.health import spec_tools as _spec_tools  # noqa: E402, F401
from genesis.mcp.health import status as _status  # noqa: E402
from genesis.mcp.health import task_tools as _task_tools  # noqa: E402
from genesis.mcp.health import update_history as _update_history  # noqa: E402
from genesis.mcp.health import validator_writes as _validator_writes  # noqa: E402, F401
from genesis.mcp.health import web_tools as _web_tools  # noqa: E402, F401
from genesis.mcp.health import zero_drop_tools as _zero_drop_tools  # noqa: E402, F401

campaign_tools = _campaign_tools
codebase = _codebase
db_schema = _db_schema
errors = _errors
manifest = _manifest
provider = _provider
session_charter_tools = _session_charter_tools
session_control = _session_control
settings = _settings
status = _status
task_tools = _task_tools
update_history = _update_history

_impl_codebase_navigate = _codebase._impl_codebase_navigate
_impl_db_schema = _db_schema._impl_db_schema
_impl_deliberate = _deliberation_tools._impl_deliberate
_impl_health_errors = _errors._impl_health_errors
_impl_health_alerts = _errors._impl_health_alerts
_impl_bootstrap_manifest = _manifest._impl_bootstrap_manifest
_impl_subsystem_heartbeats = _manifest._impl_subsystem_heartbeats
_impl_job_health = _manifest._impl_job_health
_impl_session_set_model = _session_control._impl_session_set_model
_impl_session_set_effort = _session_control._impl_session_set_effort
_impl_session_charter = _session_charter_tools._impl_session_charter
_impl_session_charter_update = _session_charter_tools._impl_session_charter_update
_impl_session_ledger_add = _session_charter_tools._impl_session_ledger_add
_impl_session_ledger_update = _session_charter_tools._impl_session_ledger_update
_impl_session_address = _session_charter_tools._impl_session_address
_impl_settings_list = _settings._impl_settings_list
_impl_settings_get = _settings._impl_settings_get
_impl_settings_update = _settings._impl_settings_update
_impl_health_status = _status._impl_health_status
_impl_task_submit = _task_tools._impl_task_submit
_impl_task_list = _task_tools._impl_task_list
_impl_task_detail = _task_tools._impl_task_detail
_impl_task_control = _task_tools._impl_task_control
_impl_module_call = _module_ops._impl_module_call
_impl_module_list = _module_ops._impl_module_list
_impl_browser_navigate = _browser._impl_browser_navigate
_impl_browser_click = _browser._impl_browser_click
_impl_browser_fill = _browser._impl_browser_fill
_impl_browser_screenshot = _browser._impl_browser_screenshot
_impl_browser_snapshot = _browser._impl_browser_snapshot
_impl_browser_run_js = _browser._impl_browser_run_js
_impl_browser_sessions = _browser._impl_browser_sessions
_impl_browser_clear_domain = _browser._impl_browser_clear_domain
_impl_update_history_recent = _update_history._impl_update_history_recent
_impl_follow_up_create = _follow_up_tools._impl_follow_up_create
_impl_follow_up_list = _follow_up_tools._impl_follow_up_list
_impl_inbox_digest = _inbox_digest._impl_inbox_digest
_impl_ego_focus_reset = _ego_tools._impl_ego_focus_reset
_impl_reflex_signal_resolve = _reflex_resolve._impl_reflex_signal_resolve
_impl_zero_drop_status = _zero_drop_tools._impl_zero_drop_status
_impl_zero_drop_ack = _zero_drop_tools._impl_zero_drop_ack
_impl_spec_list = _spec_tools._impl_spec_list

# direct_session_tools wired here
direct_session_tools = _direct_session_tools
_impl_direct_session_run = _direct_session_tools._impl_direct_session_run
_impl_direct_session_status = _direct_session_tools._impl_direct_session_status
_impl_direct_session_list = _direct_session_tools._impl_direct_session_list

# Re-export init functions for runtime wiring
init_task_tools = _task_tools.init_task_tools
init_direct_session_tools = _direct_session_tools.init_direct_session_tools
init_campaign_tools = _campaign_tools.init_campaign_tools

__all__ = [
    "mcp",
    "init_health_mcp",
    "init_task_tools",
    "init_direct_session_tools",
    "init_campaign_tools",
    "_service",
    "_event_bus",
    "_activity_tracker",
    "_job_retry_registry",
    "_alert_history",
    "_impl_db_schema",
    "_impl_health_errors",
    "_impl_health_alerts",
    "_impl_bootstrap_manifest",
    "_impl_subsystem_heartbeats",
    "_impl_job_health",
    "_impl_session_set_model",
    "_impl_session_set_effort",
    "session_charter_tools",
    "_impl_session_charter",
    "_impl_session_charter_update",
    "_impl_session_ledger_add",
    "_impl_session_ledger_update",
    "_impl_session_address",
    "_impl_settings_list",
    "_impl_settings_get",
    "_impl_settings_update",
    "_impl_health_status",
    "_impl_task_submit",
    "_impl_task_list",
    "_impl_task_detail",
    "_impl_task_control",
    "db_schema",
    "errors",
    "manifest",
    "provider",
    "session_control",
    "settings",
    "status",
    "task_tools",
    "update_history",
    "_impl_update_history_recent",
    "_browser",
    "_impl_browser_navigate",
    "_impl_browser_click",
    "_impl_browser_fill",
    "_impl_browser_screenshot",
    "_impl_browser_snapshot",
    "_impl_browser_run_js",
    "_impl_browser_sessions",
    "_impl_browser_clear_domain",
    "_follow_up_tools",
    "_impl_follow_up_create",
    "_impl_follow_up_list",
    "_inbox_digest",
    "_impl_inbox_digest",
    "_ego_tools",
    "_impl_ego_focus_reset",
    "_reflex_resolve",
    "_impl_reflex_signal_resolve",
    "_zero_drop_tools",
    "_impl_zero_drop_status",
    "_impl_zero_drop_ack",
    "_spec_tools",
    "_impl_spec_list",
    "direct_session_tools",
    "_impl_direct_session_run",
    "_impl_direct_session_status",
    "_impl_direct_session_list",
]
