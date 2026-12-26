"""Tests for campaign CRUD operations."""

from __future__ import annotations

import json


async def test_create_campaign(db):
    from genesis.db.crud import campaigns as crud

    campaign_id = await crud.create_campaign(
        db,
        id="c1",
        name="test-campaign",
        strategy_doc_path="/tmp/strategy.md",
        cron_cadence="0 */8 * * *",
        created_at="2026-06-07T00:00:00Z",
    )
    assert campaign_id == "c1"


async def test_create_campaign_defaults_to_campaign_profile(db):
    """Default session_profile must not silently grant recon or force Opus.

    The 'research' profile now loads genesis-recon (read+write) and 'interact'
    force-pins Opus + grants browser; campaigns run unattended, so the default is
    the purpose-built 'campaign' profile (health+memory+outreach, no recon, no
    model pin) instead.
    """
    from genesis.db.crud import campaigns as crud

    await crud.create_campaign(
        db,
        id="c-default",
        name="default-profile",
        strategy_doc_path="/tmp/strategy.md",
        cron_cadence="0 */8 * * *",
        created_at="2026-06-07T00:00:00Z",
    )
    row = await crud.get_campaign_by_name(db, "default-profile")
    assert row["session_profile"] == "campaign"


async def test_get_campaign_by_name(db):
    from genesis.db.crud import campaigns as crud

    await crud.create_campaign(
        db,
        id="c2",
        name="weekly-digest",
        strategy_doc_path="/tmp/strat.md",
        cron_cadence="0 */8 * * *",
        created_at="2026-06-07T00:00:00Z",
    )
    row = await crud.get_campaign_by_name(db, "weekly-digest")
    assert row is not None
    assert row["id"] == "c2"
    assert row["status"] == "active"
    assert row["model"] == "sonnet"
    assert row["effort"] == "medium"


async def test_get_campaign_by_name_missing(db):
    from genesis.db.crud import campaigns as crud

    assert await crud.get_campaign_by_name(db, "nonexistent") is None


async def test_list_campaigns_all(db):
    from genesis.db.crud import campaigns as crud

    await crud.create_campaign(
        db, id="c3", name="a", strategy_doc_path="/a",
        cron_cadence="* * * * *", created_at="2026-06-07T00:00:00Z",
    )
    await crud.create_campaign(
        db, id="c4", name="b", strategy_doc_path="/b",
        cron_cadence="* * * * *", created_at="2026-06-07T00:00:00Z",
    )
    rows = await crud.list_campaigns(db)
    assert len(rows) == 2


async def test_list_campaigns_by_status(db):
    from genesis.db.crud import campaigns as crud

    await crud.create_campaign(
        db, id="c5", name="active-one", strategy_doc_path="/a",
        cron_cadence="* * * * *", created_at="2026-06-07T00:00:00Z",
    )
    await crud.create_campaign(
        db, id="c6", name="paused-one", strategy_doc_path="/b",
        cron_cadence="* * * * *", created_at="2026-06-07T00:00:00Z",
        status="paused",
    )
    active = await crud.list_campaigns(db, status_filter="active")
    assert len(active) == 1
    assert active[0]["name"] == "active-one"


async def test_update_campaign_state(db):
    from genesis.db.crud import campaigns as crud

    await crud.create_campaign(
        db, id="c7", name="stateful", strategy_doc_path="/s",
        cron_cadence="* * * * *", created_at="2026-06-07T00:00:00Z",
    )
    new_state = {"posts_today": 2, "last_channel": "showcase"}
    await crud.update_campaign_state(db, "c7", json.dumps(new_state))

    row = await crud.get_campaign_by_name(db, "stateful")
    assert json.loads(row["state_json"]) == new_state


async def test_update_campaign_status(db):
    from genesis.db.crud import campaigns as crud

    await crud.create_campaign(
        db, id="c8", name="pausable", strategy_doc_path="/p",
        cron_cadence="* * * * *", created_at="2026-06-07T00:00:00Z",
    )
    await crud.update_campaign(
        db, "c8",
        status="paused",
        paused_at="2026-06-07T01:00:00Z",
    )
    row = await crud.get_campaign_by_name(db, "pausable")
    assert row["status"] == "paused"
    assert row["paused_at"] == "2026-06-07T01:00:00Z"


async def test_create_run(db):
    from genesis.db.crud import campaigns as crud

    await crud.create_campaign(
        db, id="c9", name="runner", strategy_doc_path="/r",
        cron_cadence="* * * * *", created_at="2026-06-07T00:00:00Z",
    )
    run_id = await crud.create_run(
        db,
        id="r1",
        campaign_id="c9",
        started_at="2026-06-07T00:30:00Z",
        trigger_type="scheduled",
    )
    assert run_id == "r1"


async def test_list_runs(db):
    from genesis.db.crud import campaigns as crud

    await crud.create_campaign(
        db, id="c10", name="with-runs", strategy_doc_path="/wr",
        cron_cadence="* * * * *", created_at="2026-06-07T00:00:00Z",
    )
    await crud.create_run(
        db, id="r2", campaign_id="c10",
        started_at="2026-06-07T00:30:00Z", trigger_type="scheduled",
    )
    await crud.create_run(
        db, id="r3", campaign_id="c10",
        started_at="2026-06-07T08:30:00Z", trigger_type="manual",
    )
    runs = await crud.list_runs(db, "c10", limit=5)
    assert len(runs) == 2
    # Most recent first
    assert runs[0]["id"] == "r3"


async def test_complete_run(db):
    from genesis.db.crud import campaigns as crud

    await crud.create_campaign(
        db, id="c11", name="completable", strategy_doc_path="/c",
        cron_cadence="* * * * *", created_at="2026-06-07T00:00:00Z",
    )
    await crud.create_run(
        db, id="r4", campaign_id="c11",
        started_at="2026-06-07T00:30:00Z", trigger_type="scheduled",
    )
    await crud.complete_run(
        db, "r4",
        outcome="success",
        summary="Posted to Discord",
        cost_usd=0.05,
        session_id="sess-abc",
        finished_at="2026-06-07T00:35:00Z",
    )
    runs = await crud.list_runs(db, "c11")
    assert runs[0]["outcome"] == "success"
    assert runs[0]["summary"] == "Posted to Discord"
    assert runs[0]["cost_usd"] == 0.05


async def test_get_daily_cost(db):
    from genesis.db.crud import campaigns as crud

    await crud.create_campaign(
        db, id="c12", name="costly", strategy_doc_path="/co",
        cron_cadence="* * * * *", created_at="2026-06-07T00:00:00Z",
    )
    await crud.create_run(
        db, id="r5", campaign_id="c12",
        started_at="2026-06-07T00:30:00Z", trigger_type="scheduled",
    )
    await crud.complete_run(
        db, "r5", outcome="success", cost_usd=0.10,
        finished_at="2026-06-07T00:35:00Z",
    )
    await crud.create_run(
        db, id="r6", campaign_id="c12",
        started_at="2026-06-07T08:30:00Z", trigger_type="scheduled",
    )
    await crud.complete_run(
        db, "r6", outcome="success", cost_usd=0.20,
        finished_at="2026-06-07T08:35:00Z",
    )
    cost = await crud.get_daily_cost(db, "c12", "2026-06-07")
    assert abs(cost - 0.30) < 0.001


# --- campaign-name hygiene: strip (never reject) control chars at the write boundary ---
# The stored name is the single source the job_id (f"campaign_{name}"), log lines, the
# job_health.job_name column, and (via JobHealthCollector) the reflection note all derive
# from. An accidental newline/control char there garbles all of them. Strip it once at the
# DB write; NON-restrictive — any printable name (punctuation, spaces, caps, emoji) is kept.


async def test_create_campaign_strips_control_chars_from_name(db):
    from genesis.db.crud import campaigns as crud

    await crud.create_campaign(
        db, id="c-strip", name="weekly\ndigest\t2026",
        strategy_doc_path="/tmp/s.md", cron_cadence="0 */8 * * *",
        created_at="2026-06-07T00:00:00Z",
    )
    row = await crud.get_campaign_by_name(db, "weekly digest 2026")
    assert row is not None, "name should be stored single-line/stripped"
    assert row["name"] == "weekly digest 2026"
    assert "\n" not in row["name"] and "\t" not in row["name"]


async def test_create_campaign_preserves_printable_name(db):
    # Option A is hygiene, NOT an allowlist — expressive printable names are untouched.
    from genesis.db.crud import campaigns as crud

    await crud.create_campaign(
        db, id="c-keep", name="Q3 Launch: AGI! 🚀",
        strategy_doc_path="/tmp/s.md", cron_cadence="0 */8 * * *",
        created_at="2026-06-07T00:00:00Z",
    )
    row = await crud.get_campaign_by_name(db, "Q3 Launch: AGI! 🚀")
    assert row is not None and row["name"] == "Q3 Launch: AGI! 🚀"


async def test_update_campaign_strips_control_chars_from_name(db):
    from genesis.db.crud import campaigns as crud

    await crud.create_campaign(
        db, id="c-upd", name="orig",
        strategy_doc_path="/tmp/s.md", cron_cadence="0 */8 * * *",
        created_at="2026-06-07T00:00:00Z",
    )
    await crud.update_campaign(db, "c-upd", name="new\nname")
    row = await crud.get_campaign_by_name(db, "new name")
    assert row is not None and row["name"] == "new name"


async def test_update_campaign_non_name_fields_unaffected(db):
    # A rename-strip must not touch other updated fields.
    from genesis.db.crud import campaigns as crud

    await crud.create_campaign(
        db, id="c-upd2", name="keeps",
        strategy_doc_path="/tmp/s.md", cron_cadence="0 */8 * * *",
        created_at="2026-06-07T00:00:00Z",
    )
    await crud.update_campaign(db, "c-upd2", status="paused")
    row = await crud.get_campaign_by_name(db, "keeps")
    assert row is not None and row["status"] == "paused"


def test_campaigns_list_uses_started_at_for_last_tick_and_includes_timezone():
    from unittest.mock import AsyncMock, MagicMock, patch

    from flask import Flask

    from genesis.dashboard.api import blueprint

    app = Flask(__name__)
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True
    client = app.test_client()

    rt = MagicMock()
    rt.is_bootstrapped = True
    rt.db = MagicMock()
    rt._campaign_runner = None

    campaign_row = {
        "id": "c-tick",
        "name": "daily-check",
        "status": "active",
        "cron_cadence": "0 9 * * *",
        "jitter_seconds": 0,
        "model": "sonnet",
        "effort": "medium",
        "session_profile": "default",
        "max_daily_cost_usd": 1.0,
        "total_runs": 1,
        "total_cost_usd": 0.05,
        "last_run_at": "2026-12-26T09:20:00Z",
        "state_json": "{}",
    }
    latest_run = {
        "campaign_id": "c-tick",
        "started_at": "2026-12-26T09:00:00Z",
        "finished_at": "2026-12-26T09:20:00Z",
        "outcome": "success",
        "skip_reason": None,
    }

    with (
        patch("genesis.dashboard.routes.campaigns._auth_or_403", return_value=None),
        patch("genesis.dashboard.routes.campaigns._runtime_or_503", return_value=(rt, None)),
        patch("genesis.db.crud.campaigns.list_campaigns", AsyncMock(return_value=[campaign_row])),
        patch("genesis.db.crud.campaigns.count_runs_by_outcome_all", AsyncMock(return_value={"c-tick": {"success": 1}})),
        patch("genesis.db.crud.campaigns.get_daily_cost_all", AsyncMock(return_value={"c-tick": 0.05})),
        patch("genesis.db.crud.campaigns.get_latest_runs_all", AsyncMock(return_value={"c-tick": latest_run})),
        patch("genesis.env.user_timezone", return_value="America/New_York"),
    ):
        resp = client.get("/api/genesis/campaigns/list")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["timezone"] == "America/New_York"
    assert len(body["campaigns"]) == 1
    assert body["campaigns"][0]["last_tick"] == "2026-12-26T09:00:00Z"
    assert body["campaigns"][0]["last_outcome"] == "success"

