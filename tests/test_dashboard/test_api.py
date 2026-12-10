"""Tests for Genesis dashboard Flask blueprint."""

from __future__ import annotations

import fcntl
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from flask import Flask

from genesis.dashboard.api import blueprint


@pytest.fixture()
def app():
    """Create a test Flask app with the dashboard blueprint."""
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True
    return app


@pytest.fixture()
def client(app):
    return app.test_client()


# ── Dashboard page ────────────────────────────────────────────────────────


def test_dashboard_page_without_template(client):
    """Dashboard route returns 404 when template doesn't exist yet (expected before Batch 4)."""
    resp = client.get("/genesis")
    # Template not created yet — 404 is expected; 200 once template exists
    assert resp.status_code in (200, 404)


def test_dashboard_page_contains_operator_controls(client):
    """Dashboard HTML includes the queue, routing, and budget controls.

    These assert that each control is PRESENT, so they anchor on the handler or
    the stable heading rather than on display text. The clear-all check used to
    match the literal "Clear all reviewed" and broke when that button began
    reporting how many rows it deletes — a label change, not a missing control,
    but indistinguishable from one at the assertion.
    """
    resp = client.get("/genesis")
    assert resp.status_code == 200
    page = resp.get_data(as_text=True)
    assert "clearAllDiscardedItems()" in page
    assert "Reload routing config" in page
    assert "Approval Queue" in page
    assert "Save budget" in page
    assert "Review routing" in page
    assert "Autonomous CLI Policy" in page


def test_settings_index_exposes_autonomous_cli_policy(client):
    """Settings index includes the autonomous CLI policy form domain."""
    resp = client.get("/api/genesis/settings")
    assert resp.status_code == 200
    data = resp.get_json()
    entry = next((row for row in data if row["name"] == "autonomous_cli_policy"), None)
    assert entry is not None
    assert entry["readonly"] is False
    assert entry["has_form"] is True


# ── Activity feed ─────────────────────────────────────────────────────────


def test_activity_empty_when_not_bootstrapped(client):
    """Activity endpoint returns empty list when runtime not bootstrapped."""
    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = False
    mock_rt.event_bus = None

    with patch("genesis.runtime.GenesisRuntime") as MockRT:
        MockRT.instance.return_value = mock_rt
        resp = client.get("/api/genesis/activity")
        assert resp.status_code == 200
        assert resp.get_json() == []


def test_activity_returns_serialized_events(client):
    """Activity endpoint returns serialized event dicts."""
    from genesis.observability.types import GenesisEvent, Severity, Subsystem

    events = [
        GenesisEvent(
            subsystem=Subsystem.ROUTING,
            severity=Severity.INFO,
            event_type="test.event",
            message="test message",
            timestamp="2026-03-13T14:00:00Z",
            details={"key": "value"},
        ),
    ]

    mock_bus = MagicMock()
    mock_bus.recent_events.return_value = events

    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = True
    mock_rt.event_bus = mock_bus

    with patch("genesis.runtime.GenesisRuntime") as MockRT:
        MockRT.instance.return_value = mock_rt
        resp = client.get("/api/genesis/activity")
        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data) == 1
        assert data[0]["subsystem"] == "routing"
        assert data[0]["event_type"] == "test.event"
        assert data[0]["details"] == {"key": "value"}


def test_activity_respects_filters(client):
    """Activity endpoint passes filters to recent_events."""
    mock_bus = MagicMock()
    mock_bus.recent_events.return_value = []

    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = True
    mock_rt.event_bus = mock_bus

    with patch("genesis.runtime.GenesisRuntime") as MockRT:
        MockRT.instance.return_value = mock_rt
        resp = client.get(
            "/api/genesis/activity?limit=10&min_severity=warning&subsystem=routing"
        )
        assert resp.status_code == 200

        from genesis.observability.types import Severity, Subsystem

        mock_bus.recent_events.assert_called_once_with(
            limit=10,
            min_severity=Severity.WARNING,
            subsystem=Subsystem.ROUTING,
        )


# ── Config files ──────────────────────────────────────────────────────────


def test_config_files_returns_list(client):
    """Config files endpoint returns a list."""
    resp = client.get("/api/genesis/config-files")
    assert resp.status_code == 200
    data = resp.get_json()
    assert isinstance(data, list)


def test_config_files_absolute_paths(client):
    """Config files endpoint returns absolute paths."""
    resp = client.get("/api/genesis/config-files")
    data = resp.get_json()
    for item in data:
        assert item["path"].startswith("/"), f"Path not absolute: {item['path']}"


def test_config_files_have_categories(client):
    """Every config file has a category."""
    resp = client.get("/api/genesis/config-files")
    data = resp.get_json()
    valid_categories = {
        "identity", "reflection", "triage", "skills",
        "system", "routing", "outreach", "inbox", "channels",
        "security", "recon", "learning", "config",
        "memory-feedback", "memory-project", "memory-user",
        "memory-reference", "memory-index",
    }
    for item in data:
        assert item["category"] in valid_categories, f"Bad category: {item}"


def test_config_files_have_editable_and_syntax_fields(client):
    """Every config file has editable (bool) and syntax fields."""
    resp = client.get("/api/genesis/config-files")
    data = resp.get_json()
    for item in data:
        assert "editable" in item, f"Missing editable: {item['name']}"
        assert "syntax" in item, f"Missing syntax: {item['name']}"
        assert item["syntax"] in ("yaml", "markdown"), f"Bad syntax: {item}"


def test_claude_md_read_only(client):
    """CLAUDE.md cannot be updated via PUT."""
    resp = client.put(
        "/api/genesis/config-files/CLAUDE.md",
        json={"content": "hacked"},
    )
    assert resp.status_code == 403


def test_protected_paths_blocked(client):
    """protected_paths.yaml cannot be updated via PUT."""
    resp = client.put(
        "/api/genesis/config-files/protected_paths.yaml",
        json={"content": "hacked: true"},
    )
    assert resp.status_code == 404  # _resolve_file_for_write returns None


def test_yaml_validation_rejects_bad_syntax(client):
    """Invalid YAML returns 422 with error detail."""
    resp = client.put(
        "/api/genesis/config-files/outreach.yaml",
        json={"content": "bad:\n  - [\ninvalid"},
    )
    assert resp.status_code == 422
    data = resp.get_json()
    assert "Invalid YAML" in data["error"]


def test_delete_non_memory_blocked(client):
    """DELETE only works for memory/* files."""
    resp = client.delete("/api/genesis/config-files/outreach.yaml")
    assert resp.status_code == 403


def test_path_traversal_blocked(client):
    """Path traversal attempts return 404, not file content."""
    resp = client.get("/api/genesis/config-files/../../../etc/passwd")
    assert resp.status_code == 404


# ── Provider activity ─────────────────────────────────────────────────────


def test_provider_activity_empty_when_not_bootstrapped(client):
    """Provider activity returns empty list when runtime not bootstrapped."""
    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = False
    mock_rt.activity_tracker = None

    with patch("genesis.runtime.GenesisRuntime") as MockRT:
        MockRT.instance.return_value = mock_rt
        resp = client.get("/api/genesis/provider-activity")
        assert resp.status_code == 200
        assert resp.get_json() == []


def test_provider_activity_returns_summaries(client):
    """Provider activity endpoint returns tracker summaries."""
    from genesis.observability.provider_activity import ProviderActivityTracker

    tracker = ProviderActivityTracker()
    tracker.record("ollama_embedding", latency_ms=50, success=True)
    tracker.record("mistral_embedding", latency_ms=100, success=True)

    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = True
    mock_rt.activity_tracker = tracker

    with patch("genesis.runtime.GenesisRuntime") as MockRT:
        MockRT.instance.return_value = mock_rt
        resp = client.get("/api/genesis/provider-activity")
        assert resp.status_code == 200


def test_autonomous_cli_policy_endpoint_uses_runtime_export_status(client):
    """Autonomous CLI policy endpoint returns exporter status when available."""
    mock_exporter = MagicMock()
    mock_exporter.status.return_value = {
        "effective_policy": {
            "autonomous_cli_fallback_enabled": True,
            "manual_approval_required": False,
            "reask_interval_hours": 24,
            "approval_channel": "telegram",
            "shared_export_enabled": True,
            "source": "config:autonomous_cli_policy.yaml",
        },
        "last_export_at": "2026-04-04T12:00:00+00:00",
        "last_export_path": "/tmp/shared/guardian/autonomous_cli_policy.json",
        "last_export_error": None,
    }
    mock_rt = MagicMock()
    mock_rt._autonomous_cli_policy_exporter = mock_exporter

    with patch("genesis.runtime.GenesisRuntime") as MockRT:
        MockRT.instance.return_value = mock_rt
        resp = client.get("/api/genesis/autonomous-cli-policy")

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["effective_policy"]["manual_approval_required"] is False
    assert data["last_export_path"].endswith("autonomous_cli_policy.json")


def test_provider_activity_filters_by_name(client):
    """Provider activity endpoint can filter by provider name."""
    from genesis.observability.provider_activity import ProviderActivityTracker

    tracker = ProviderActivityTracker()
    tracker.record("ollama_embedding", latency_ms=50, success=True)
    tracker.record("mistral_embedding", latency_ms=100, success=True)

    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = True
    mock_rt.activity_tracker = tracker

    with patch("genesis.runtime.GenesisRuntime") as MockRT:
        MockRT.instance.return_value = mock_rt
        resp = client.get("/api/genesis/provider-activity?provider=ollama_embedding")
        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data) == 1
        assert data[0]["provider"] == "ollama_embedding"


# ── Subsystems endpoint ──────────────────────────────────────────────


def test_subsystems_returns_sorted_list(client):
    """Subsystems endpoint returns sorted enum values."""
    resp = client.get("/api/genesis/subsystems")
    assert resp.status_code == 200
    data = resp.get_json()
    assert isinstance(data, list)
    assert "routing" in data
    assert "dashboard" in data
    assert data == sorted(data)


# ── Config file content endpoint ─────────────────────────────────────


def test_config_file_content_not_found(client):
    """Config file content endpoint returns 404 for unknown files."""
    resp = client.get("/api/genesis/config-files/NONEXISTENT.md")
    assert resp.status_code == 404


def test_config_file_content_returns_content(client):
    """Config file content returns file content for known files."""
    # First get the list to find a real file
    list_resp = client.get("/api/genesis/config-files")
    files = list_resp.get_json()
    if not files:
        pytest.skip("No config files found")
    resp = client.get(f"/api/genesis/config-files/{files[0]['name']}")
    assert resp.status_code == 200
    data = resp.get_json()
    assert "content" in data
    assert len(data["content"]) > 0


# ── Deferred queue management ────────────────────────────────────────────


def test_clear_deferred_item_endpoint(client):
    """Discarded/expired deferred items can be cleared individually."""
    cursor = MagicMock(rowcount=1)
    mock_db = MagicMock()
    mock_db.execute = AsyncMock(return_value=cursor)
    mock_db.commit = AsyncMock()

    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = True
    mock_rt.db = mock_db

    with patch("genesis.runtime.GenesisRuntime") as MockRT:
        MockRT.instance.return_value = mock_rt
        resp = client.delete("/api/genesis/deferred/item-123/clear")

    assert resp.status_code == 200
    assert resp.get_json() == {"cleared": 1}
    mock_db.execute.assert_awaited_once_with(
        "DELETE FROM deferred_work_queue WHERE id = ? AND status IN ('discarded', 'expired')",
        ("item-123",),
    )
    mock_db.commit.assert_awaited_once()


def test_clear_all_deferred_items_endpoint(client):
    """Discarded/expired deferred items can be cleared in bulk."""
    cursor = MagicMock(rowcount=3)
    mock_db = MagicMock()
    mock_db.execute = AsyncMock(return_value=cursor)
    mock_db.commit = AsyncMock()

    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = True
    mock_rt.db = mock_db

    with patch("genesis.runtime.GenesisRuntime") as MockRT:
        MockRT.instance.return_value = mock_rt
        resp = client.delete("/api/genesis/deferred/all/clear")

    assert resp.status_code == 200
    assert resp.get_json() == {"cleared": 3}
    mock_db.execute.assert_awaited_once_with(
        "DELETE FROM deferred_work_queue WHERE status IN ('discarded', 'expired')"
    )
    mock_db.commit.assert_awaited_once()


# ── Budget configuration ────────────────────────────────────────────────


def test_set_budget_creates_or_updates_budget(client):
    """Budget POST accepts supported types and persists a new active budget."""
    mock_db = MagicMock()
    mock_db.execute = AsyncMock()
    mock_db.commit = AsyncMock()

    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = True
    mock_rt.db = mock_db

    with patch("genesis.runtime.GenesisRuntime") as MockRT:
        MockRT.instance.return_value = mock_rt
        resp = client.post(
            "/api/genesis/budgets",
            json={"budget_type": "weekly", "limit_usd": 12.5, "warning_pct": 0.65},
        )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["budget_type"] == "weekly"
    assert data["limit_usd"] == 12.5
    assert mock_db.execute.await_count == 2
    first_call = mock_db.execute.await_args_list[0]
    assert first_call.args == (
        "UPDATE budgets SET active = 0 WHERE budget_type = ? AND active = 1",
        ("weekly",),
    )
    second_call = mock_db.execute.await_args_list[1]
    assert "INSERT INTO budgets" in second_call.args[0]
    assert second_call.args[1][1:4] == ("weekly", 12.5, 0.65)
    mock_db.commit.assert_awaited_once()


def test_set_budget_rejects_invalid_budget_type(client):
    """Budget POST rejects unsupported budget types."""
    mock_db = MagicMock()
    mock_db.execute = AsyncMock()
    mock_db.commit = AsyncMock()

    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = True
    mock_rt.db = mock_db

    with patch("genesis.runtime.GenesisRuntime") as MockRT:
        MockRT.instance.return_value = mock_rt
        resp = client.post(
            "/api/genesis/budgets",
            json={"budget_type": "yearly", "limit_usd": 50, "warning_pct": 0.5},
        )

    assert resp.status_code == 400
    assert "budget_type must be daily/weekly/monthly" in resp.get_json()["error"]
    mock_db.execute.assert_not_called()
    mock_db.commit.assert_not_called()


# ── Routing configuration ───────────────────────────────────────────────


def test_routing_config_read_includes_call_sites(client):
    """Routing config read exposes configured call sites for the dashboard editor."""
    mock_cfg = SimpleNamespace()
    mock_cfg.disabled_providers = {}
    mock_cfg.providers = {
        "openrouter-sonnet": SimpleNamespace(
            name="openrouter-sonnet",
            provider_type="openrouter",
            model_id="anthropic/claude-sonnet-4-6-20250514",
            is_free=False,
        ),
    }
    mock_cfg.call_sites = {
        "autonomous_executor_reasoning": SimpleNamespace(
            chain=["openrouter-sonnet"],
            default_paid=True,
            never_pays=False,
            retry_profile="background",
            dispatch="dual",
        ),
    }
    mock_router = MagicMock()
    mock_router._daily_budget = None
    mock_router.config = mock_cfg
    mock_router.breakers = {"openrouter-sonnet": MagicMock(state=MagicMock(value="closed"))}
    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = True
    mock_rt.router = mock_router

    with patch("genesis.runtime.GenesisRuntime") as MockRT:
        MockRT.instance.return_value = mock_rt
        resp = client.get("/api/genesis/routing/config")

    assert resp.status_code == 200
    data = resp.get_json()
    assert "autonomous_executor_reasoning" in data["call_sites"]
    assert data["call_sites"]["autonomous_executor_reasoning"]["chain"] == ["openrouter-sonnet"]
    assert data["call_sites"]["autonomous_executor_reasoning"]["default_paid"] is True


def test_routing_config_read_shows_the_running_dispatch_not_the_file(client):
    """After a refused reload the router keeps its previous config, while a fresh
    load of the broken file falls back to the base. The editor must show the
    dispatch that is actually running, not the one on disk."""
    mock_cfg = SimpleNamespace(disabled_providers={}, providers={})
    mock_cfg.call_sites = {
        "31_site": SimpleNamespace(
            chain=[], default_paid=False, never_pays=False,
            retry_profile="default", dispatch="cli",
        ),
        "32_site": SimpleNamespace(
            chain=[], default_paid=False, never_pays=False,
            retry_profile="default", dispatch="api",
        ),
    }
    mock_router = MagicMock()
    mock_router._daily_budget = None
    mock_router.config = mock_cfg
    mock_router.breakers = {}
    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = True
    mock_rt.router = mock_router
    on_disk = {
        "call_sites": {
            "31_site": {"dispatch": "dual", "cc_model": "Sonnet"},
            "32_site": {"chain": []},
        }
    }

    with (
        patch("genesis.runtime.GenesisRuntime") as MockRT,
        patch("genesis.routing.config._load_effective", return_value=(None, on_disk)),
    ):
        MockRT.instance.return_value = mock_rt
        resp = client.get("/api/genesis/routing/config")

    assert resp.status_code == 200
    sites = resp.get_json()["call_sites"]
    assert sites["31_site"]["dispatch"] == "cli"
    assert sites["31_site"]["cc_model"] == "Sonnet"
    # Nothing on disk names a dispatch here; the running mode is still shown.
    assert sites["32_site"]["dispatch"] == "api"


def test_routing_config_read_surfaces_daily_budget_counters(client):
    """WIRING: a daily-exhausted provider reads "closed" in cb_states while
    every call skips it, so the route must surface the ledger's counters —
    unit-named, only for daily-limited providers. Uses a REAL ledger: a
    MagicMock would answer truthy for status() whatever the route did."""
    from genesis.routing.daily_budget import DailyBudgetLedger
    from genesis.routing.types import CallResult, ProviderConfig

    limited = ProviderConfig(
        name="limited", provider_type="groq", model_id="m", is_free=True,
        rpm_limit=None, open_duration_s=120, rpd_limit=10, tpd_limit=1000,
    )
    unlimited = ProviderConfig(
        name="unlimited", provider_type="google", model_id="m", is_free=True,
        rpm_limit=None, open_duration_s=120,
    )
    import tempfile
    from pathlib import Path as _P
    with tempfile.TemporaryDirectory() as td:
        ledger = DailyBudgetLedger(state_path=_P(td) / "b.json")
        ledger.record(
            limited,
            CallResult(success=True, content="x", input_tokens=5, output_tokens=5),
        )

        mock_cfg = SimpleNamespace()
        mock_cfg.disabled_providers = {}
        mock_cfg.providers = {"limited": limited, "unlimited": unlimited}
        mock_cfg.call_sites = {}
        mock_router = MagicMock()
        mock_router._daily_budget = ledger
        mock_router.config = mock_cfg
        mock_router.breakers = {}
        mock_rt = MagicMock()
        mock_rt.is_bootstrapped = True
        mock_rt.router = mock_router

        with patch("genesis.runtime.GenesisRuntime") as MockRT:
            MockRT.instance.return_value = mock_rt
            resp = client.get("/api/genesis/routing/config")

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["daily_budget"] == {
        "limited": {
            "requests_used": 1, "rpd_limit": 10,
            "tokens_used": 10, "tpd_limit": 1000,
            "exhausted": False,
        },
    }
    assert "unlimited" not in data["daily_budget"]


def test_routing_config_read_reports_why_a_breaker_is_not_closed(client):
    """WIRING: the route must actually emit `cb_detail.opened_by`.

    The frontend tests drive `breakerVerdict`/`breakerTooltip` from synthetic
    payloads, which proves the rendering and not that anything produces the
    data. This drives REAL CircuitBreaker objects through the real route, so a
    rename or a dropped key fails here rather than silently rendering every
    provider as probe-suspected.

    Uses real breakers rather than mocks deliberately: `opened_by` is derived
    from `_opened_by_call`, and a MagicMock would answer truthy for it whatever
    the production code did.
    """
    from genesis.routing.circuit_breaker import CircuitBreakerRegistry
    from genesis.routing.types import ErrorCategory, ProviderConfig

    def _p(name):
        return ProviderConfig(
            name=name, provider_type="openrouter", model_id="m",
            is_free=True, rpm_limit=None, open_duration_s=120,
        )

    names = ["healthy-1", "call-dead", "probe-suspect"]
    t = [0.0]
    reg = CircuitBreakerRegistry(
        {n: _p(n) for n in names}, clock=lambda: t[0], persist=False,
    )
    # call-dead: real calls failed → OPEN, opened_by == "call"
    for _ in range(3):
        reg.get("call-dead").record_failure(ErrorCategory.PERMANENT)
    # probe-suspect: a probe blip only → HALF_OPEN, opened_by == "probe"
    reg.get("probe-suspect").probe_suspect()

    mock_cfg = SimpleNamespace()
    mock_cfg.disabled_providers = {}
    mock_cfg.providers = {
        n: SimpleNamespace(name=n, provider_type="openrouter", model_id="m", is_free=True)
        for n in names
    }
    mock_cfg.call_sites = {}
    mock_router = MagicMock()
    mock_router._daily_budget = None
    mock_router.config = mock_cfg
    mock_router.breakers = reg
    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = True
    mock_rt.router = mock_router

    with patch("genesis.runtime.GenesisRuntime") as MockRT:
        MockRT.instance.return_value = mock_rt
        resp = client.get("/api/genesis/routing/config")

    assert resp.status_code == 200
    detail = resp.get_json()["cb_detail"]

    assert detail["healthy-1"] == {"state": "closed", "opened_by": None}
    assert detail["call-dead"] == {"state": "open", "opened_by": "call"}, (
        "a call-tripped breaker must report opened_by='call' — the dashboard "
        "uses it to say WHY, and defaulting to 'probe' understates a real outage"
    )
    assert detail["probe-suspect"] == {"state": "half_open", "opened_by": "probe"}

    # cb_states must keep its plain-string shape — several consumers lowercase
    # it directly, so widening it into an object would break them silently.
    assert resp.get_json()["cb_states"]["call-dead"] == "open"


def test_routing_config_update_endpoint(client):
    """Routing updates persist through the config helper and hot-reload the router."""
    from unittest.mock import AsyncMock

    mock_router = MagicMock()
    mock_router._daily_budget = None
    # scan_dlq_orphans_after_reload is awaited by the async route handler;
    # it must be an AsyncMock returning an int so the `await` resolves.
    mock_router.scan_dlq_orphans_after_reload = AsyncMock(return_value=0)
    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = True
    mock_rt.router = mock_router
    fake_config = object()

    with (
        patch("genesis.runtime.GenesisRuntime") as MockRT,
        patch("genesis.routing.config.update_call_site_in_yaml", return_value=fake_config) as update_call_site,
    ):
        MockRT.instance.return_value = mock_rt
        resp = client.put(
            "/api/genesis/routing/config/2_triage",
            json={
                "chain": ["groq_llama", "openrouter_haiku"],
                "default_paid": True,
                "never_pays": False,
            },
        )

    assert resp.status_code == 200
    assert resp.get_json() == {
        "ok": True,
        "call_site_id": "2_triage",
        "dlq_orphans_expired": 0,
    }
    update_call_site.assert_called_once()
    mock_router.reload_config.assert_called_once_with(fake_config)
    mock_router.scan_dlq_orphans_after_reload.assert_awaited_once()


def test_routing_config_reload_endpoint(client):
    """Routing reload reads config from disk and hot-reloads the router."""
    from unittest.mock import AsyncMock

    mock_router = MagicMock()
    mock_router._daily_budget = None
    mock_router.scan_dlq_orphans_after_reload = AsyncMock(return_value=0)
    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = True
    mock_rt.router = mock_router
    fake_config = object()

    with (
        patch("genesis.runtime.GenesisRuntime") as MockRT,
        patch("genesis.routing.config.load_config", return_value=fake_config) as load_config,
    ):
        MockRT.instance.return_value = mock_rt
        resp = client.post("/api/genesis/routing/reload")

    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "dlq_orphans_expired": 0}
    load_config.assert_called_once()
    # An operator-initiated reload of a broken overlay must be REFUSED, keeping
    # the running config, not quietly swapped for the base config the boot path
    # falls back to.
    assert load_config.call_args.kwargs.get("strict_overlay") is True
    mock_router.reload_config.assert_called_once_with(fake_config)
    mock_router.scan_dlq_orphans_after_reload.assert_awaited_once()


def test_routing_reload_refuses_an_unparseable_overlay(client, tmp_path):
    """The real strict loader, against the shipped base: an overlay that is not
    YAML is refused with a 400 and the running config is kept, the same way
    boot refuses it."""
    from unittest.mock import AsyncMock

    import genesis.routing.config as routing_config

    broken = tmp_path / "model_routing.local.yaml"
    broken.write_text("providers: [unclosed\n")
    mock_router = MagicMock()
    mock_router.scan_dlq_orphans_after_reload = AsyncMock(return_value=0)
    mock_rt = MagicMock()
    mock_rt.is_bootstrapped = True
    mock_rt.router = mock_router

    with (
        patch("genesis.runtime.GenesisRuntime") as MockRT,
        patch.object(routing_config, "_local_path_for", lambda _path: broken),
    ):
        MockRT.instance.return_value = mock_rt
        resp = client.post("/api/genesis/routing/reload")

    assert resp.status_code == 400
    assert resp.get_json() == {"error": "Config parse failed"}
    mock_router.reload_config.assert_not_called()


def test_settings_put_gate_disable_requires_confirmation(client, tmp_path):
    """Dashboard PUT disabling the mandatory approval gate without the
    confirm flag must 409 and write NOTHING; with the flag it applies
    (2026-08-18: an unconfirmed PUT used to flip it silently)."""
    with (
        patch("genesis.mcp.health.settings._CONFIG_DIR", tmp_path),
        patch("genesis.mcp.health.settings._USER_CONFIG_DIR", tmp_path),
        patch(
            "genesis.dashboard.routes.settings._notify_gate_disabled",
            new=AsyncMock(),
        ) as notify,
    ):
        resp = client.put(
            "/api/genesis/settings/autonomous_cli_policy",
            json={"manual_approval_required": False},
        )
        assert resp.status_code == 409
        assert "confirm_disable_approval_gate" in resp.get_json()["details"]
        assert not (tmp_path / "autonomous_cli_policy.local.yaml").exists()
        notify.assert_not_awaited()

        resp2 = client.put(
            "/api/genesis/settings/autonomous_cli_policy",
            json={
                "manual_approval_required": False,
                "confirm_disable_approval_gate": True,
            },
        )
        assert resp2.status_code == 200
        written = (tmp_path / "autonomous_cli_policy.local.yaml").read_text()
        assert "manual_approval_required: false" in written
        assert written.startswith("# set-by: user via dashboard PUT")
        notify.assert_awaited_once()


def test_settings_put_gate_already_off_does_not_realert(client, tmp_path):
    """Codex P2: the dashboard PUTs the WHOLE config, so a save that still
    carries manual_approval_required=false while the gate was ALREADY off must
    NOT re-fire the disable alert — only a genuine true→false transition
    notifies (otherwise the 0-window path would spam on every autonomous-cli
    settings save)."""
    with (
        patch("genesis.mcp.health.settings._CONFIG_DIR", tmp_path),
        patch("genesis.mcp.health.settings._USER_CONFIG_DIR", tmp_path),
        patch(
            "genesis.dashboard.routes.settings._notify_gate_disabled",
            new=AsyncMock(),
        ) as notify,
    ):
        # First PUT: a genuine disable (transition True→False) → notifies once.
        r1 = client.put(
            "/api/genesis/settings/autonomous_cli_policy",
            json={
                "manual_approval_required": False,
                "confirm_disable_approval_gate": True,
            },
        )
        assert r1.status_code == 200
        notify.assert_awaited_once()
        notify.reset_mock()

        # Second PUT: gate already off, save still carries false (+confirm) →
        # NO transition → NO new alert.
        r2 = client.put(
            "/api/genesis/settings/autonomous_cli_policy",
            json={
                "manual_approval_required": False,
                "confirm_disable_approval_gate": True,
            },
        )
        assert r2.status_code == 200
        notify.assert_not_awaited()


def test_surplus_put_actually_persists_merge(client, tmp_path):
    """Deep-review SHOULD-FIX lock (pre-existing bug): the surplus PUT
    discarded _deep_merge's return (it is PURE) and wrote the UNMERGED
    overlay back while returning ok=True — user changes silently vanished."""
    with (
        patch("genesis.mcp.health.settings._CONFIG_DIR", tmp_path),
        patch("genesis.mcp.health.settings._USER_CONFIG_DIR", tmp_path),
    ):
        resp = client.put(
            "/api/genesis/surplus/config",
            json={"enabled": True},
        )
        if resp.status_code == 404:
            import pytest as _pytest

            _pytest.skip("surplus config route not registered in this blueprint")
        assert resp.status_code == 200
        import yaml as _yaml

        written = _yaml.safe_load((tmp_path / "surplus.local.yaml").read_text())
        assert written.get("enabled") is True


@pytest.mark.parametrize("route", ["/api/genesis/settings/surplus", "/api/genesis/surplus/config"])
def test_dashboard_config_write_times_out_without_replacing_overlay(client, tmp_path, monkeypatch, route):
    config = tmp_path / "config"
    config.mkdir()
    overlay = config / "surplus.local.yaml"
    before = "# preserve this exact file\nenabled: false\n"
    overlay.write_text(before)
    monkeypatch.setattr("genesis._config_overlay._CONFIG_LOCK_TIMEOUT", 0.05)
    monkeypatch.setattr("genesis.mcp.health.settings._CONFIG_DIR", config)
    monkeypatch.setattr("genesis.mcp.health.settings._USER_CONFIG_DIR", config)

    with (tmp_path / ".config-write.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert client.put(route, json={"enabled": True}).status_code == 503
        assert overlay.read_text() == before

    assert client.put(route, json={"enabled": True}).status_code == 200
    assert "enabled: true" in overlay.read_text()


def test_settings_put_string_false_does_not_confirm_gate_disable(client, tmp_path):
    """Security lock: bool('false') is True — a stringly-typed confirm flag
    must NOT satisfy the gate-disable confirmation."""
    with (
        patch("genesis.mcp.health.settings._CONFIG_DIR", tmp_path),
        patch("genesis.mcp.health.settings._USER_CONFIG_DIR", tmp_path),
    ):
        resp = client.put(
            "/api/genesis/settings/autonomous_cli_policy",
            json={
                "manual_approval_required": False,
                "confirm_disable_approval_gate": "false",
            },
        )
        assert resp.status_code == 409
        assert not (tmp_path / "autonomous_cli_policy.local.yaml").exists()
