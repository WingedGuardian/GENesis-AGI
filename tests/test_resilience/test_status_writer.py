"""Tests for StatusFileWriter."""

from __future__ import annotations

import json

import pytest

from genesis.resilience.state import (
    CCStatus,
    EmbeddingStatus,
    ResilienceStateMachine,
)
from genesis.resilience.status_writer import StatusFileWriter


@pytest.fixture
def sm():
    return ResilienceStateMachine()


class TestStatusFileWriter:
    async def test_correct_json_structure(self, sm, tmp_path):
        path = tmp_path / "status.json"
        writer = StatusFileWriter(state_machine=sm, path=str(path))
        await writer.write()

        data = json.loads(path.read_text())
        assert "timestamp" in data
        assert data["resilience_state"]["cloud"] == "NORMAL"
        assert data["resilience_state"]["memory"] == "NORMAL"
        assert data["resilience_state"]["embedding"] == "NORMAL"
        assert data["resilience_state"]["cc"] == "NORMAL"
        assert data["queue_depths"]["deferred_work"] == 0
        assert data["queue_depths"]["dead_letter"] == 0
        assert data["queue_depths"]["pending_embeddings"] == 0
        assert data["last_recovery"] is None
        assert "normal" in data["human_summary"].lower()

    async def test_summary_reflects_worst_axis(self, sm, tmp_path):
        sm.update_embedding(EmbeddingStatus.QUEUED)
        sm.update_cc(CCStatus.THROTTLED)

        path = tmp_path / "status.json"
        writer = StatusFileWriter(state_machine=sm, path=str(path))
        await writer.write()

        data = json.loads(path.read_text())
        assert "embedding" in data["human_summary"].lower()
        assert "throttled" in data["human_summary"].lower()

    async def test_creates_parent_directory(self, sm, tmp_path):
        path = tmp_path / "subdir" / "deep" / "status.json"
        writer = StatusFileWriter(state_machine=sm, path=str(path))
        await writer.write()
        assert path.exists()

    async def test_handles_none_queues(self, sm, tmp_path):
        path = tmp_path / "status.json"
        writer = StatusFileWriter(
            state_machine=sm,
            deferred_queue=None,
            dead_letter=None,
            pending_embeddings_db=None,
            path=str(path),
        )
        await writer.write()
        data = json.loads(path.read_text())
        assert data["queue_depths"]["deferred_work"] == 0
        assert data["queue_depths"]["dead_letter"] == 0
        assert data["queue_depths"]["pending_embeddings"] == 0

    async def test_summary_reflects_failing_jobs(self, sm, tmp_path):
        """Jobs with 2+ consecutive failures appear in human_summary."""
        from unittest.mock import MagicMock

        rt = MagicMock()
        rt.job_health = {
            "calibration": {"consecutive_failures": 3, "last_error": "json parse"},
            "harvest": {"consecutive_failures": 0},
        }
        path = tmp_path / "status.json"
        writer = StatusFileWriter(state_machine=sm, runtime=rt, path=str(path))
        await writer.write()
        data = json.loads(path.read_text())
        assert "1 scheduled job(s) failing" in data["human_summary"]
        assert data["failing_jobs"] == ["calibration"]

    async def test_no_failing_jobs_shows_normal(self, sm, tmp_path):
        from unittest.mock import MagicMock

        rt = MagicMock()
        rt.job_health = {
            "calibration": {"consecutive_failures": 0},
        }
        path = tmp_path / "status.json"
        writer = StatusFileWriter(state_machine=sm, runtime=rt, path=str(path))
        await writer.write()
        data = json.loads(path.read_text())
        assert "normal" in data["human_summary"].lower()
        assert "failing_jobs" not in data

    async def test_writes_surplus_success_pulse(self, sm, tmp_path):
        """#4072: the in-memory surplus_dispatch last_success reaches status.json,
        so the standalone health MCP (no runtime of its own) can judge liveness."""
        from unittest.mock import MagicMock

        rt = MagicMock()
        rt.job_health = {
            "surplus_dispatch": {
                "last_run": "2026-01-01T00:05:00+00:00",
                "last_success": "2026-01-01T00:00:00+00:00",
                "consecutive_failures": 1,
            },
        }
        path = tmp_path / "status.json"
        writer = StatusFileWriter(state_machine=sm, runtime=rt, path=str(path))
        await writer.write()
        data = json.loads(path.read_text())
        # last_success, NOT last_run: a failed dispatch also sets last_run.
        assert data["liveness_pulses"] == {"surplus_dispatch": "2026-01-01T00:00:00+00:00"}
        # The watchdog's key is untouched.
        assert data["scheduler_heartbeats"]["surplus"] == "2026-01-01T00:05:00+00:00"

    async def test_failure_only_surplus_entry_writes_no_pulse(self, sm, tmp_path):
        from unittest.mock import MagicMock

        rt = MagicMock()
        rt.job_health = {
            "surplus_dispatch": {
                "last_run": "2026-01-01T00:05:00+00:00",
                "consecutive_failures": 3,
            },
        }
        path = tmp_path / "status.json"
        writer = StatusFileWriter(state_machine=sm, runtime=rt, path=str(path))
        await writer.write()
        data = json.loads(path.read_text())
        assert "liveness_pulses" not in data

    async def test_no_runtime_is_safe(self, sm, tmp_path):
        """StatusFileWriter works without runtime (backward compat)."""
        path = tmp_path / "status.json"
        writer = StatusFileWriter(state_machine=sm, path=str(path))
        await writer.write()
        data = json.loads(path.read_text())
        assert "normal" in data["human_summary"].lower()

    async def test_includes_queue_depths(self, sm, tmp_path, db):
        from unittest.mock import AsyncMock

        deferred = AsyncMock()
        deferred.count_pending = AsyncMock(return_value=12)
        dead = AsyncMock()
        dead.get_pending_count = AsyncMock(return_value=3)

        path = tmp_path / "status.json"
        writer = StatusFileWriter(
            state_machine=sm,
            deferred_queue=deferred,
            dead_letter=dead,
            pending_embeddings_db=db,
            path=str(path),
        )
        await writer.write()
        data = json.loads(path.read_text())
        assert data["queue_depths"]["deferred_work"] == 12
        assert data["queue_depths"]["dead_letter"] == 3
        # pending_embeddings comes from actual db (should be 0 in empty db)
        assert data["queue_depths"]["pending_embeddings"] == 0
        assert "15 items queued" in data["human_summary"]


class TestReflexBlock:
    """The reflex block only appears when a real dict of stats exists —
    a mock runtime / absent ingestor must never poison the JSON write."""

    async def test_real_stats_dict_included(self, sm, tmp_path):
        from unittest.mock import MagicMock

        rt = MagicMock()
        rt.job_health = {}
        rt._reflex_ingestor.stats = {
            "enabled": True,
            "queued": 2,
            "processed": 7,
            "dropped": 0,
        }
        path = tmp_path / "status.json"
        writer = StatusFileWriter(state_machine=sm, runtime=rt, path=str(path))
        await writer.write()
        data = json.loads(path.read_text())
        assert data["reflex"] == {
            "enabled": True,
            "queued": 2,
            "processed": 7,
            "dropped": 0,
        }

    async def test_mock_runtime_without_real_stats_omits_block(self, sm, tmp_path):
        from unittest.mock import MagicMock

        rt = MagicMock()  # .stats resolves to a MagicMock, not a dict
        rt.job_health = {}
        path = tmp_path / "status.json"
        writer = StatusFileWriter(state_machine=sm, runtime=rt, path=str(path))
        await writer.write()
        data = json.loads(path.read_text())
        assert "reflex" not in data

    async def test_no_runtime_omits_block(self, sm, tmp_path):
        path = tmp_path / "status.json"
        writer = StatusFileWriter(state_machine=sm, path=str(path))
        await writer.write()
        data = json.loads(path.read_text())
        assert "reflex" not in data


class TestStartupProgressRetired:
    """#5988: the first successful status publish ends the boot's progress record."""

    @pytest.fixture(autouse=True)
    def _progress(self, tmp_path, monkeypatch):
        from genesis.util import startup_progress

        monkeypatch.setenv("GENESIS_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("INVOCATION_ID", "inv-w")
        monkeypatch.setattr(startup_progress, "_retired", False)
        return startup_progress

    async def test_first_publish_clears_the_record(self, sm, tmp_path, _progress):
        _progress.begin("post_check")
        writer = StatusFileWriter(state_machine=sm, path=str(tmp_path / "status.json"))
        await writer.write()
        assert not _progress.path().exists()
        assert _progress.write("post_check", 1) is False

    async def test_a_failed_publish_leaves_the_record(self, sm, tmp_path, _progress):
        _progress.begin("post_check")
        blocker = tmp_path / "status.json"
        blocker.mkdir()  # os.replace onto a directory fails; _publish logs it
        writer = StatusFileWriter(state_machine=sm, path=str(blocker))
        await writer.write()
        assert _progress.read_live("inv-w") is not None

    async def test_the_clear_never_runs_on_the_event_loop(self, sm, tmp_path, _progress, monkeypatch):
        """#5988: on the slow disk this feature exists for, a clear on the loop
        stalls every coroutine. A heartbeat on the loop must keep ticking."""
        import asyncio
        import time

        real_clear = _progress.clear

        def slow_clear():
            time.sleep(1.0)
            real_clear()

        # Warm the snapshot's first-call imports, which are not under test.
        await StatusFileWriter(state_machine=sm, path=str(tmp_path / "warm.json")).write()
        monkeypatch.setattr(_progress, "clear", slow_clear)
        _progress.begin("post_check")
        gaps: list[float] = []

        async def heartbeat():
            last = time.monotonic()
            while True:
                await asyncio.sleep(0.01)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        beat = asyncio.create_task(heartbeat())
        await asyncio.sleep(0.02)
        writer = StatusFileWriter(state_machine=sm, path=str(tmp_path / "status.json"))
        await writer.write()
        await asyncio.sleep(0.2)
        beat.cancel()
        assert not _progress.path().exists()
        assert max(gaps) < 0.5, max(gaps)
