"""A campaign must not stall on a finished session, or wait on one silently (#6238)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.campaigns import runner as runner_mod
from genesis.campaigns.runner import CampaignRunner, _check_session_status
from genesis.db.crud import campaigns as crud
from genesis.db.crud import cc_sessions

pytestmark = pytest.mark.asyncio


_NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return _NOW.astimezone(tz)


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    monkeypatch.setattr(runner_mod, "datetime", _FrozenDatetime)


@pytest.fixture
def runner(db):
    sessions = MagicMock()
    sessions.spawn = AsyncMock(return_value="sess-next")
    return CampaignRunner(db=db, session_runner=sessions)


async def _session(db, sid, status, *, reason=None, metadata=None):
    now = _NOW.isoformat()
    await cc_sessions.create(
        db, id=sid, session_type="background_task", model="sonnet",
        effort="medium", source_tag="campaign", started_at=now, last_activity_at=now,
    )
    await cc_sessions.update_status(db, sid, status=status, outcome_reason=reason)
    await db.execute(
        "UPDATE cc_sessions SET metadata = ? WHERE id = ?", (json.dumps(metadata or {}), sid),
    )
    await db.commit()


async def _pending_campaign(db, tmp_path, *, age=timedelta(hours=1)):
    doc = tmp_path / "strategy.md"
    doc.write_text("# Test strategy\n")
    started = (_NOW - age).isoformat()
    await crud.create_campaign(
        db, id="camp", name="camp", strategy_doc_path=str(doc),
        cron_cadence="0 */6 * * *", created_at=started, pre_checks="[]",
        state_json=json.dumps({"_pending_session_id": "sess-old", "_pending_run_id": "run-old"}),
    )
    await crud.create_run(db, id="run-old", campaign_id="camp", started_at=started)


async def _state(db):
    return json.loads((await crud.get_campaign(db, "camp"))["state_json"])


@pytest.mark.parametrize(
    ("status", "outcome"), [("completed", "success"), ("failed", "error"), ("expired", "error")],
)
async def test_reaper_captures_every_terminal_status(db, runner, tmp_path, status, outcome):
    await _session(db, "sess-old", status)
    await _pending_campaign(db, tmp_path)

    await runner._reap_pending_sessions()

    assert (await crud.get_run(db, "run-old"))["outcome"] == outcome
    assert await _state(db) == {}
    result = await runner.campaign_tick("camp")
    assert result["outcome"] == "dispatched"
    assert (await _state(db))["_pending_session_id"] == "sess-next"


async def test_tick_captures_expired_session_with_its_reason(db, runner, tmp_path):
    await _session(db, "sess-old", "expired", reason="expired_idle")
    await _pending_campaign(db, tmp_path)

    result = await runner.campaign_tick("camp")

    assert result["outcome"] == "dispatched"
    run = await crud.get_run(db, "run-old")
    assert run["outcome"] == "error"
    assert "expired" in run["summary"] and "expired_idle" in run["summary"]


async def test_expired_session_still_held_by_runner_is_waited_on(db, runner, tmp_path):
    await _session(db, "sess-old", "expired", reason="expired_idle")
    await _pending_campaign(db, tmp_path)
    sessions = runner._session_runner
    sessions.active_session_ids.return_value = frozenset({"sess-old"})

    await runner._reap_pending_sessions()
    result = await runner.campaign_tick("camp")

    assert result["skip_reason"] == "pending_session_still_running"
    assert (await crud.get_run(db, "run-old"))["outcome"] == "pending"
    assert (await _state(db))["_pending_session_id"] == "sess-old"
    sessions.spawn.assert_not_called()

    sessions.active_session_ids.return_value = frozenset()
    result = await runner.campaign_tick("camp")

    assert result["outcome"] == "dispatched"
    assert (await crud.get_run(db, "run-old"))["outcome"] == "error"


async def test_expired_park_delivery_reads_as_failure(db):
    now = _NOW.isoformat()
    await _session(db, "sess-old", "failed", metadata={"park_id": "rlp-1"})
    await db.execute(
        """INSERT INTO cc_rate_limit_parks
           (id, kind, dedup_key, payload_json, status, created_at, updated_at)
           VALUES ('rlp-1', 'direct_session', 'dk1', '{}', 'resumed', ?, ?)""",
        (now, now),
    )
    await _session(
        db, "sess-retry", "expired", reason="expired_idle",
        metadata={"caller_context": "rate_limit_resume:rlp-1"},
    )

    held = await _check_session_status(
        db, "sess-old", live_session_ids=lambda: frozenset({"sess-retry"}),
    )
    assert held is None

    result = await _check_session_status(db, "sess-old", live_session_ids=frozenset())

    assert result is not None
    assert result["success"] is False
    assert "expired_idle" in result["output_text"]


async def test_long_wait_on_one_session_is_visible(db, runner, tmp_path, caplog):
    await _session(db, "sess-old", "active")
    await _pending_campaign(db, tmp_path, age=timedelta(hours=30))

    with patch("genesis.runtime.GenesisRuntime") as rt_cls, caplog.at_level(logging.WARNING):
        await runner._tick_wrapper("camp", "campaign_camp")

    health = rt_cls.instance.return_value
    health.record_job_success.assert_not_called()
    call = health.record_job_failure.call_args
    assert call.args[0] == "campaign_camp"
    assert "sess-old" in call.args[1]
    assert call.kwargs == {"retry": False}
    assert "sess-old" in caplog.text
    skip = (await crud.list_runs(db, "camp", limit=1))[0]
    assert skip["skip_reason"] == "pending_session_still_running"
    assert skip["summary"] == call.args[1]
    assert (await _state(db))["_pending_session_id"] == "sess-old"


async def test_short_wait_stays_quiet(db, runner, tmp_path):
    await _session(db, "sess-old", "active")
    await _pending_campaign(db, tmp_path, age=timedelta(hours=20))

    with patch("genesis.runtime.GenesisRuntime") as rt_cls:
        await runner._tick_wrapper("camp", "campaign_camp")

    rt_cls.instance.return_value.record_job_success.assert_called_once_with("campaign_camp")
    skip = (await crud.list_runs(db, "camp", limit=1))[0]
    assert skip["outcome"] == "skip" and skip["summary"] is None


async def test_expired_session_with_open_park_is_waited_on(db):
    # park_id was stored but the write of `failed` was lost, so the row expired.
    now = _NOW.isoformat()
    await _session(db, "sess-old", "expired", reason="expired_idle", metadata={"park_id": "rlp-1"})
    await db.execute(
        """INSERT INTO cc_rate_limit_parks
           (id, kind, dedup_key, payload_json, status, created_at, updated_at)
           VALUES ('rlp-1', 'direct_session', 'dk1', '{}', 'parked', ?, ?)""",
        (now, now),
    )
    await db.commit()

    assert await _check_session_status(db, "sess-old") is None

    await db.execute("UPDATE cc_rate_limit_parks SET status = 'cancelled'")
    await db.commit()
    result = await _check_session_status(db, "sess-old")
    assert result["success"] is False and "cancelled" in result["output_text"]


async def test_expired_session_waits_when_its_park_cannot_be_read(db):
    await _session(db, "sess-old", "expired", reason="expired_idle", metadata={"park_id": "rlp-1"})

    result = await _check_session_status(db, "sess-old")
    assert result["success"] is False and "expired_idle" in result["output_text"]

    class FlakyDb:
        async def execute(self, sql, *args):
            if "FROM cc_rate_limit_parks" in sql:
                raise RuntimeError("database is locked")
            return await db.execute(sql, *args)

    assert await _check_session_status(FlakyDb(), "sess-old") is None
