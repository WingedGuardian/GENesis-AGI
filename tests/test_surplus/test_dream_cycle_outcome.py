"""The scheduled job's health reports whether weekly dream work completed."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.memory import dream_cycle
from genesis.runtime import GenesisRuntime
from genesis.surplus.jobs.dream import run_dream_cycle


@pytest.mark.parametrize(
    ("report", "expected_marker"),
    [
        ({"errors": []}, None),
        ({"errors": [{"phase": "entity_resolution", "error": "ReadTimeout"}]}, "entity_resolution"),
        ({"errors": [], "centrality": {"error": "worker unavailable"}}, "centrality"),
        ({"errors": [], "aborted": "low_memory"}, "low_memory"),
    ],
)
async def test_dream_cycle_job_health(monkeypatch, report, expected_marker):
    runtime = MagicMock(paused=False)
    monkeypatch.setattr(GenesisRuntime, "instance", lambda: runtime)
    monkeypatch.setattr(dream_cycle, "run", AsyncMock(return_value=report))
    observed = AsyncMock()
    monkeypatch.setattr("genesis.db.crud.observations.create", observed)

    await run_dream_cycle()

    if expected_marker is None:
        runtime.record_job_success.assert_called_once_with("dream_cycle")
        runtime.record_job_failure.assert_not_called()
        expected_outcome = "complete"
    else:
        runtime.record_job_success.assert_not_called()
        runtime.record_job_failure.assert_called_once()
        assert expected_marker in str(runtime.record_job_failure.call_args)
        expected_outcome = "aborted" if "aborted" in report else "partial"
    assert expected_outcome in observed.call_args.kwargs["content"]
    assert runtime._heavy_workload is None


async def test_a_centrality_skip_is_a_complete_week_that_names_the_skip(monkeypatch):
    runtime = MagicMock(paused=False)
    monkeypatch.setattr(GenesisRuntime, "instance", lambda: runtime)
    report = {
        "errors": [],
        # Real-shaped: entity resolution always reports its "skipped" pair count.
        "entity_resolution": {"skipped": 3, "errors": [], "failure_counts": {}},
        "centrality": {"not_applicable": "centrality worker is disabled"},
    }
    monkeypatch.setattr(dream_cycle, "run", AsyncMock(return_value=report))
    observed = AsyncMock()
    monkeypatch.setattr("genesis.db.crud.observations.create", observed)

    await run_dream_cycle()

    runtime.record_job_success.assert_called_once_with("dream_cycle")
    runtime.record_job_failure.assert_not_called()
    content = observed.call_args.kwargs["content"]
    assert "weekly clustering, complete" in content
    assert "centrality (skipped: centrality worker is disabled)" in content
    assert "entity_resolution" not in content


def test_entity_resolution_skip_count_never_hides_its_errors():
    """Entity resolution's "skipped" is a count of pairs, not a skipped phase."""
    from genesis.surplus.jobs.dream import _weekly_outcome

    report = {
        "errors": [],
        "entity_resolution": {"skipped": 3, "errors": ["a", "b"], "failure_counts": {"audit/write": 4}},
        "centrality": {"not_applicable": "centrality worker is disabled"},
    }
    assert _weekly_outcome(report) == (
        "partial",
        "entity_resolution (6 item error(s)), centrality (skipped: centrality worker is disabled)",
    )


@pytest.mark.parametrize(
    ("report", "retry"),
    [
        ({"errors": [], "centrality": {"error": "centrality worker exited 4"}}, False),
        ({"errors": [], "aborted": "low_memory"}, True),
    ],
)
async def test_only_a_partial_week_skips_the_consecutive_failure_retry(monkeypatch, report, retry):
    runtime = MagicMock(paused=False)
    monkeypatch.setattr(GenesisRuntime, "instance", lambda: runtime)
    monkeypatch.setattr(dream_cycle, "run", AsyncMock(return_value=report))
    monkeypatch.setattr("genesis.db.crud.observations.create", AsyncMock())

    await run_dream_cycle()

    runtime.record_job_failure.assert_called_once()
    assert runtime.record_job_failure.call_args.kwargs["retry"] is retry


@pytest.mark.parametrize("phase", ["clustering", "worklist_persist"])
async def test_item_failure_reaches_weekly_health_and_report(db, monkeypatch, phase):
    points = [
        SimpleNamespace(id=point_id, payload={"wing": "memory", "room": "store"})
        for point_id in ("a", "b")
    ]
    qdrant = MagicMock()
    qdrant.scroll.return_value = (points, None)
    qdrant.retrieve.return_value = []
    runtime = GenesisRuntime()
    runtime._db = db
    runtime._router = MagicMock()
    runtime._memory_store = SimpleNamespace(qdrant_client=qdrant)
    monkeypatch.setattr(GenesisRuntime, "instance", lambda: runtime)
    monkeypatch.setattr(runtime, "_persist_job_health", MagicMock())
    monkeypatch.setattr(dream_cycle, "_read_mem_available_mb", lambda: None)
    for phase_path in (
        "dream_link_repair.run_link_repair",
        "dream_entity_scan.run_entity_resolution",
        "dream_orphan_detection.run_orphan_detection",
        "dream_centrality.run_centrality_recompute",
    ):
        monkeypatch.setattr(f"genesis.memory.{phase_path}", AsyncMock(return_value={}))

    await run_dream_cycle()
    first_success = runtime.job_health["dream_cycle"]["last_success"]
    if phase == "clustering":
        qdrant.retrieve.side_effect = TimeoutError
    else:
        # The tiny fixture ties at the activation percentile; retain it for the insert test.
        monkeypatch.setenv("GENESIS_DREAM_SHIELD_DISABLED", "1")
        candidates = [{"id": p.id, "wing": "memory", "room": "store", "payload": p.payload} for p in points]
        monkeypatch.setattr(dream_cycle, "_cluster_bucket", AsyncMock(return_value=[candidates]))
        await db.execute(
            """CREATE TRIGGER fail_fixture_enqueue BEFORE INSERT ON deferred_work_queue
               BEGIN SELECT RAISE(ABORT, 'fixture enqueue failure'); END""",
        )
    await run_dream_cycle()

    health = runtime.job_health["dream_cycle"]
    assert health["last_success"] == first_success
    assert health["last_error"] == f"partial: {phase} (1 item error(s))"
    assert health["consecutive_failures"] == 1
    rows = await db.execute_fetchall(
        "SELECT content FROM observations WHERE type = 'dream_cycle_report' ORDER BY created_at",
    )
    assert len(rows) == 2
    assert "weekly clustering, complete" in rows[0][0]
    assert "weekly clustering, partial" in rows[1][0]


# --- #5285: a failed phase names its error, within the 500-character cap ---

_RAISING_PHASES = (
    "cross_wing", "shield", "worklist_persist", "link_repair",
    "entity_resolution", "orphan_detection", "centrality",
)


def test_a_raised_phase_carries_its_error_text():
    from genesis.surplus.jobs.dream import _weekly_outcome

    report = {"errors": [{"phase": "entity_resolution", "error": "ReadTimeout: timed out"}]}
    assert _weekly_outcome(report) == (
        "partial", "entity_resolution (failed: ReadTimeout: timed out)",
    )


def test_a_phase_result_error_carries_its_text():
    from genesis.surplus.jobs.dream import _weekly_outcome

    report = {"errors": [], "centrality": {"error": "centrality worker exited 4"}}
    assert _weekly_outcome(report)[1] == "centrality (failed: centrality worker exited 4)"


def test_every_failed_phase_stays_named_within_the_cap():
    from genesis.surplus.jobs.dream import _weekly_outcome

    report = {"errors": [{"phase": p, "error": "x" * 500} for p in _RAISING_PHASES]}
    outcome, summary = _weekly_outcome(report)

    assert outcome == "partial"
    assert len(summary) <= 500
    for phase in _RAISING_PHASES:
        assert f"{phase} (failed: x" in summary, phase


def test_no_room_left_renders_failed_without_text():
    """A summary already at the cap leaves a share of 0: the phase is still named."""
    from genesis.surplus.jobs.dream import _weekly_outcome

    report = {
        "errors": [{"phase": "shield", "error": "boom"}],
        "centrality": {"not_applicable": "n" * 480},
    }
    summary = _weekly_outcome(report)[1]
    assert summary.startswith("shield (failed), centrality (skipped: n")
    assert len(summary) <= 500


def test_a_skipped_phase_takes_no_share_of_the_cap():
    from genesis.surplus.jobs.dream import _weekly_outcome

    report = {
        "errors": [{"phase": "centrality", "error": "x" * 500}, {"phase": "shield", "error": "y" * 500}],
        "centrality": {"not_applicable": "disabled"},
    }
    summary = _weekly_outcome(report)[1]
    assert "centrality (skipped: disabled)" in summary
    assert len(summary) == 500  # shield alone takes all the room left


def test_an_empty_error_text_renders_as_failed():
    from genesis.surplus.jobs.dream import _weekly_outcome

    assert _weekly_outcome({"errors": [{"phase": "shield", "error": ""}]})[1] == "shield (failed)"


@pytest.mark.parametrize(
    ("phase", "target"),
    [
        ("shield", "genesis.memory.dream_shield.compute_shield_state"),
        ("worklist_persist", "genesis.memory.dream_cycle._persist_worklist"),
        ("link_repair", "genesis.memory.dream_link_repair.run_link_repair"),
        ("orphan_detection", "genesis.memory.dream_orphan_detection.run_orphan_detection"),
        ("centrality", "genesis.memory.dream_centrality.run_centrality_recompute"),
    ],
)
async def test_a_message_less_phase_error_still_names_its_type(db, monkeypatch, phase, target):
    """AM-2: a phase whose exception has no message records the exception type."""
    points = [
        SimpleNamespace(id=point_id, payload={"wing": "memory", "room": "store"})
        for point_id in ("a", "b")
    ]
    qdrant = MagicMock()
    qdrant.scroll.return_value = (points, None)
    qdrant.retrieve.return_value = []
    runtime = GenesisRuntime()
    runtime._db = db
    runtime._router = MagicMock()
    runtime._memory_store = SimpleNamespace(qdrant_client=qdrant)
    monkeypatch.setattr(GenesisRuntime, "instance", lambda: runtime)
    monkeypatch.setattr(runtime, "_persist_job_health", MagicMock())
    monkeypatch.setattr(dream_cycle, "_read_mem_available_mb", lambda: None)
    for phase_path in (
        "dream_link_repair.run_link_repair",
        "dream_entity_scan.run_entity_resolution",
        "dream_orphan_detection.run_orphan_detection",
        "dream_centrality.run_centrality_recompute",
    ):
        monkeypatch.setattr(f"genesis.memory.{phase_path}", AsyncMock(return_value={}))
    candidates = [{"id": p.id, "wing": "memory", "room": "store", "payload": p.payload} for p in points]
    monkeypatch.setattr(dream_cycle, "_cluster_bucket", AsyncMock(return_value=[candidates]))
    monkeypatch.setattr(target, AsyncMock(side_effect=TimeoutError()))

    await run_dream_cycle()

    last_error = runtime.job_health["dream_cycle"]["last_error"]
    assert f"{phase} (failed: TimeoutError: )" in last_error, last_error
