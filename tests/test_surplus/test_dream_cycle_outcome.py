"""The scheduled job's health reports whether weekly dream work completed."""

import json
import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from qdrant_client import QdrantClient, models

from genesis.db.connection import SerializedConnection
from genesis.memory import dream_cycle
from genesis.memory.dream_entity_scan import run_entity_resolution as _real_entity_resolution
from genesis.resilience.deferred_work import DeferredWorkQueue
from genesis.runtime import GenesisRuntime
from genesis.surplus.jobs import dream as dream_job
from genesis.surplus.jobs.dream import run_dream_cycle, run_dream_synthesis_drain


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


@pytest.mark.parametrize(
    ("phase", "detail"),
    [
        ("clustering", "1 item error(s)"),
        ("cross_wing", "1 item error(s)"),
        # A failed phase names its error (#5285), the exception type even when
        # its message is empty.
        ("shield", "failed: RuntimeError: "),
        ("worklist_persist", "failed: IntegrityError: fixture enqueue failure"),
        ("writer_close", "failed: RuntimeError: fixture close failure"),
        ("write_and_close", "failed: IntegrityError: fixture enqueue failure"),
        ("entity_resolution", "failed: TimeoutError: "),
    ],
)
async def test_weekly_publication_and_health_on_phase_failure(file_db, monkeypatch, phase, detail):
    db = file_db
    points = [
        SimpleNamespace(id=point_id, payload={"wing": "memory", "room": "store"})
        for point_id in ("a", "b")
    ]
    qdrant = MagicMock()
    qdrant.scroll.return_value = (points, None)
    qdrant.retrieve.return_value = [
        SimpleNamespace(id=point.id, vector=[1.0, 0.0]) for point in points
    ]
    runtime = _scheduled_runtime(db, qdrant, monkeypatch)

    await run_dream_cycle()
    first_success = runtime.job_health["dream_cycle"]["last_success"]
    prior_cluster = [
        {"id": p.id, "wing": "memory", "room": "store", "payload": p.payload} for p in points
    ]
    await dream_cycle._persist_worklist(db, [prior_cluster], weekly_run_id="previous")
    prior_queue = await db.execute_fetchall("SELECT id, payload_json FROM deferred_work_queue")
    if phase == "clustering":
        qdrant.retrieve.side_effect = TimeoutError
    elif phase == "cross_wing":
        monkeypatch.setattr(
            dream_cycle, "_cross_wing_scan", AsyncMock(return_value=([], {"search/TimeoutError": 1})),
        )
    elif phase == "shield":
        monkeypatch.setattr(
            "genesis.memory.dream_shield.compute_shield_state", AsyncMock(side_effect=RuntimeError),
        )
    elif phase in {"worklist_persist", "writer_close", "write_and_close"}:
        # Keep the tiny cluster, which ties at the activation percentile.
        monkeypatch.setenv("GENESIS_DREAM_SHIELD_DISABLED", "1")
        monkeypatch.setattr(dream_cycle, "_cluster_bucket", AsyncMock(return_value=[prior_cluster]))
    if phase in {"worklist_persist", "write_and_close"}:
        await db.execute(
            """CREATE TRIGGER fail_fixture_enqueue BEFORE INSERT ON deferred_work_queue
               BEGIN SELECT RAISE(ABORT, 'fixture enqueue failure'); END""",
        )
        await db.commit()
    if phase == "entity_resolution":
        monkeypatch.setattr(
            "genesis.memory.dream_entity_scan.run_entity_resolution",
            AsyncMock(side_effect=TimeoutError),
        )

    close = SerializedConnection.close

    async def close_then_raise(connection):
        await close(connection)
        if connection is not db:
            raise RuntimeError("fixture close failure")

    with monkeypatch.context() as patcher:
        if phase in {"writer_close", "write_and_close"}:
            patcher.setattr(SerializedConnection, "close", close_then_raise)
        await run_dream_cycle()

    new_queue = await db.execute_fetchall("SELECT id, payload_json FROM deferred_work_queue")
    if phase == "writer_close":
        assert len(new_queue) == 1
        assert new_queue[0]["id"] != prior_queue[0]["id"]
    else:
        assert new_queue == ([] if phase == "entity_resolution" else prior_queue)
    health = runtime.job_health["dream_cycle"]
    assert health["last_success"] == first_success
    reported_phase = {
        "writer_close": "worklist_writer_close", "write_and_close": "worklist_persist",
    }.get(phase, phase)
    assert health["last_error"] == f"partial: {reported_phase} ({detail})"
    assert health["consecutive_failures"] == 1
    rows = await db.execute_fetchall(
        "SELECT content FROM observations WHERE type = 'dream_cycle_report' ORDER BY created_at",
    )
    assert len(rows) == 2
    assert "weekly clustering, complete" in rows[0][0]
    assert "weekly clustering, partial" in rows[1][0]
    assert ("prior worklist kept" in rows[1][0]) is (phase in {"clustering", "cross_wing", "shield"})
    assert ("worklist publication error" in rows[1][0]) is (reported_phase == "worklist_persist")
    if phase == "writer_close":
        assert "1 enqueued for daily drain" in rows[1][0]


@pytest.mark.parametrize(
    "prior", ["drained", "omitted_vectors", "pending", "shield_failure", "count_failure"],
)
async def test_an_incomplete_week_publishes_unless_prior_work_is_pending(file_db, monkeypatch, prior):
    """A partial scan replaces a drained worklist, never pending work or an unshielded list."""
    db = file_db
    points = [
        SimpleNamespace(id=point_id, payload={"wing": "memory", "room": "store"})
        for point_id in ("a", "b")
    ]
    qdrant = MagicMock()
    qdrant.scroll.return_value = (points, None)
    qdrant.retrieve.return_value = [
        SimpleNamespace(id=point.id, vector=[1.0, 0.0]) for point in points
    ]
    runtime = _scheduled_runtime(db, qdrant, monkeypatch)
    cluster = [
        {"id": p.id, "wing": "memory", "room": "store", "payload": p.payload} for p in points
    ]
    monkeypatch.setenv("GENESIS_DREAM_SHIELD_DISABLED", "1")
    await dream_cycle._persist_worklist(db, [cluster], weekly_run_id="previous")
    if prior != "pending":
        await db.execute("UPDATE deferred_work_queue SET status = 'completed'")
        await db.commit()
    if prior == "omitted_vectors":
        # A successful lookup that returns no vector for any searched point.
        qdrant.retrieve.return_value = []
    else:
        monkeypatch.setattr(dream_cycle, "_cluster_bucket", AsyncMock(return_value=[cluster]))
        monkeypatch.setattr(
            dream_cycle, "_cross_wing_scan",
            AsyncMock(return_value=([], {"search/TimeoutError": 1})),
        )
    if prior == "shield_failure":
        monkeypatch.setattr(
            "genesis.memory.dream_shield.compute_shield_state", AsyncMock(side_effect=RuntimeError),
        )
    if prior == "count_failure":
        monkeypatch.setattr(DeferredWorkQueue, "count_pending", AsyncMock(side_effect=RuntimeError))

    await run_dream_cycle()

    rows = await db.execute_fetchall(
        "SELECT json_extract(payload_json, '$.weekly_run_id') FROM deferred_work_queue "
        "WHERE status = 'pending'",
    )
    pending_runs = [row[0] for row in rows]
    published = prior in {"drained", "omitted_vectors"}
    if prior == "drained":
        assert len(pending_runs) == 1
        assert pending_runs[0] != "previous"
    else:
        # The omitted-vector scan publishes its empty fresh list.
        assert pending_runs == (["previous"] if prior == "pending" else [])
    health = runtime.job_health["dream_cycle"]
    assert health.get("last_success") is None
    assert health["last_error"].startswith("partial: ")
    if prior == "omitted_vectors":
        assert "clustering (2 item error(s))" in health["last_error"]
    else:
        assert "cross_wing (1 item error(s))" in health["last_error"]
    if prior == "count_failure":
        assert "worklist_pending_count (failed: RuntimeError: )" in health["last_error"]
    report = await db.execute_fetchall(
        "SELECT content FROM observations WHERE type = 'dream_cycle_report'",
    )
    assert "weekly clustering, partial" in report[0][0]
    assert ("partial worklist published" in report[0][0]) is published
    assert ("prior worklist kept" in report[0][0]) is not published


def _scheduled_runtime(db, qdrant, monkeypatch):
    runtime = GenesisRuntime()
    runtime._db = db
    runtime._router = MagicMock()
    runtime._memory_store = SimpleNamespace(qdrant_client=qdrant)
    monkeypatch.setattr(GenesisRuntime, "instance", lambda: runtime)
    monkeypatch.setattr(runtime, "_persist_job_health", MagicMock())
    monkeypatch.setattr("genesis.runtime._job_health._append_job_run_event", MagicMock())
    monkeypatch.setattr("genesis.runtime._job_health._persist_job_start", MagicMock())
    monkeypatch.setattr(dream_cycle, "_read_mem_available_mb", lambda: None)
    for phase_path in (
        "dream_link_repair.run_link_repair",
        "dream_entity_scan.run_entity_resolution",
        "dream_orphan_detection.run_orphan_detection",
        "dream_centrality.run_centrality_recompute",
    ):
        monkeypatch.setattr(f"genesis.memory.{phase_path}", AsyncMock(return_value={}))

    return runtime


def _memory_qdrant():
    qdrant = QdrantClient(location=":memory:", force_disable_check_same_thread=True)
    qdrant.create_collection(
        dream_cycle.COLLECTION,
        vectors_config=models.VectorParams(size=2, distance=models.Distance.COSINE),
    )
    qdrant.upsert(dream_cycle.COLLECTION, points=[
        models.PointStruct(
            id=f"00000000-0000-4000-8000-{point_id:012d}",
            vector=[1.0, 0.0],
            payload={"wing": "memory", "room": "store", "content": f"fixture {point_id}"},
        )
        for point_id in (1, 2)
    ])
    return qdrant


@pytest.mark.parametrize("failure", ["timeout", "omitted_points"])
async def test_weekly_failure_leaves_work_for_the_scheduled_daily_drain(file_db, monkeypatch, failure):
    qdrant = _memory_qdrant()
    try:
        monkeypatch.setenv("GENESIS_DREAM_SHIELD_DISABLED", "1")
        monkeypatch.delenv("GENESIS_DREAM_CYCLE_LIVE", raising=False)
        runtime = _scheduled_runtime(file_db, qdrant, monkeypatch)
        queue = DeferredWorkQueue(file_db)

        await run_dream_cycle()
        before = await queue.next_pending(work_type=dream_cycle.WORKLIST_WORK_TYPE)
        assert before is not None
        first_success = runtime.job_health["dream_cycle"]["last_success"]
        assert first_success
        with monkeypatch.context() as patcher:
            timeout = TimeoutError if failure == "timeout" else None
            patcher.setattr(qdrant, "retrieve", MagicMock(side_effect=timeout, return_value=[]))
            await run_dream_cycle()
        after = await queue.next_pending(work_type=dream_cycle.WORKLIST_WORK_TYPE)
        assert after["id"] == before["id"]
        health = runtime.job_health["dream_cycle"]
        assert health["last_success"] == first_success
        assert health["last_error"] == (
            "partial: clustering (2 item error(s))" if failure == "omitted_points"
            else "partial: clustering (1 item error(s))"
        )
        assert health["consecutive_failures"] == 1

        await run_dream_synthesis_drain()
        rows = await file_db.execute_fetchall(
            "SELECT status, attempts FROM deferred_work_queue WHERE id = ?", (before["id"],),
        )
        assert [tuple(row) for row in rows] == [("completed", 1)]
        reports = await file_db.execute_fetchall(
            "SELECT content FROM observations WHERE type = 'dream_synthesis_drain_report'",
        )
        assert "SHADOW: 1 drained, 1 would merge" in reports[0][0]
        runtime.router.route_call.assert_not_called()

        await run_dream_cycle()
        replacement = await queue.next_pending(work_type=dream_cycle.WORKLIST_WORK_TYPE)
        assert replacement["id"] != before["id"]
        assert json.loads(replacement["payload_json"])["weekly_run_id"] != json.loads(
            before["payload_json"],
        )["weekly_run_id"]
        assert runtime.job_health["dream_cycle"]["consecutive_failures"] == 0
    finally:
        qdrant.close()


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


# ── Restart protection renews while the run works (#6092) ─────────────────


async def _run_job(db, monkeypatch, fake_run):
    """Run the weekly job over ``fake_run`` with a real runtime; return it and the observation."""
    runtime = _scheduled_runtime(db, MagicMock(), monkeypatch)
    observed = AsyncMock()
    monkeypatch.setattr("genesis.db.crud.observations.create", observed)
    monkeypatch.setattr(dream_cycle, "run", fake_run)
    await run_dream_cycle()
    assert runtime.heavy_workload is None  # the job clears its flag at the end
    return runtime, observed.call_args.kwargs["content"]


async def _held_while_running(db, monkeypatch, gaps):
    """Return the flag seen after each step of a fake run.

    Each step ages the flag by its gap in seconds (time passing with no
    progress), then reports progress the way the real run does. Nothing reads
    the flag in between, so the renewal's own expiry check is what is tested.
    """
    held = []

    async def fake_run(*, progress, **_kwargs):
        runtime = GenesisRuntime.instance()
        for seconds in gaps:
            if runtime._heavy_workload_since is not None:  # None once expired
                runtime._heavy_workload_since -= timedelta(seconds=seconds)
            progress()
            held.append(runtime.heavy_workload)
        return {"errors": []}

    await _run_job(db, monkeypatch, fake_run)
    return held


async def test_a_run_making_progress_keeps_restart_protection_past_two_hours(db, monkeypatch):
    """Three 50-minute stretches with progress: 2.5 hours in all, protected throughout."""
    assert await _held_while_running(db, monkeypatch, [3000] * 3) == ["dream_cycle"] * 3


async def test_a_run_with_no_progress_for_two_hours_loses_restart_protection(db, monkeypatch):
    """A run stuck for two hours loses the flag, and its next progress does not win it back."""
    assert await _held_while_running(db, monkeypatch, [600, 7300, 60]) == ["dream_cycle", None, None]


async def test_renewal_is_bounded_six_hours_after_the_flag_was_set(db, monkeypatch):
    seen = {}

    async def fake_run(*, progress, **_kwargs):
        runtime = GenesisRuntime.instance()
        seen["set_at"] = runtime._heavy_workload_since
        real_renew = runtime.renew_heavy_workload

        def spy(label, *, until):
            seen["call"] = (label, until)
            real_renew(label, until=until)

        monkeypatch.setattr(runtime, "renew_heavy_workload", spy)
        progress()
        return {"errors": []}

    await _run_job(db, monkeypatch, fake_run)

    assert seen["call"] == ("dream_cycle", seen["set_at"] + timedelta(hours=6))


async def test_past_the_ceiling_progress_stops_renewing_and_says_so(db, monkeypatch, caplog):
    monkeypatch.setattr(dream_job, "_WEEKLY_PROTECTION_CEILING", timedelta(0))
    clocks = []

    async def fake_run(*, progress, **_kwargs):
        runtime = GenesisRuntime.instance()
        clocks.append(runtime._heavy_workload_since)  # when the flag was set
        for _ in range(2):
            progress()
            clocks.append(runtime._heavy_workload_since)
        return {"errors": []}

    with caplog.at_level(logging.WARNING, logger="genesis.surplus.jobs.dream"):
        runtime, content = await _run_job(db, monkeypatch, fake_run)

    # Not renewed: the clock is still the moment the flag was set.
    assert clocks[0] is not None and clocks == [clocks[0]] * 3
    assert caplog.text.count("restart-protection ceiling") == 1
    assert "restart protection never renewed (its ceiling was reached)" in content
    assert runtime.job_health["dream_cycle"]["consecutive_failures"] == 0


async def test_a_failing_renewal_is_logged_once_and_the_run_still_succeeds(db, monkeypatch, caplog):
    async def fake_run(*, progress, **_kwargs):
        runtime = GenesisRuntime.instance()
        monkeypatch.setattr(
            runtime, "renew_heavy_workload", MagicMock(side_effect=RuntimeError("boom")),
        )
        progress()
        progress()
        return {"errors": []}

    with caplog.at_level(logging.WARNING, logger="genesis.surplus.jobs.dream"):
        runtime, content = await _run_job(db, monkeypatch, fake_run)

    assert caplog.text.count("could not renew its heavy-workload flag") == 1
    assert "RuntimeError: boom" in caplog.text
    assert "restart protection never renewed, " in content
    health = runtime.job_health["dream_cycle"]
    assert health["consecutive_failures"] == 0 and health.get("last_success")


async def test_the_real_weekly_run_keeps_its_flag_through_five_hours_of_work(file_db, monkeypatch):
    """End to end: the real job, run and entity resolution over a real (in-memory) store.

    Both chunk loops renew the real runtime flag. Each renewal first ages the
    flag by 50 minutes, as if the chunk had taken that long, so six renewals
    cover five hours, far past the two-hour expiry. (The ceiling runs on the
    real clock, so this test never nears it; other tests cover the ceiling.)
    """
    from genesis.memory import dream_entity_scan

    qdrant = QdrantClient(location=":memory:", force_disable_check_same_thread=True)
    try:
        qdrant.create_collection(
            dream_cycle.COLLECTION,
            vectors_config=models.VectorParams(size=2, distance=models.Distance.COSINE),
        )
        qdrant.upsert(dream_cycle.COLLECTION, points=[
            models.PointStruct(
                id=f"00000000-0000-4000-8000-{n:012d}",
                vector=[1.0, n / 10],
                payload={
                    "wing": "memory", "room": "store", "content": f"fixture {n}",
                    "confidence": 0.5, "created_at": "2026-12-01T00:00:00+00:00",
                },
            )
            for n in range(6)
        ])
        monkeypatch.setenv("GENESIS_DREAM_SHIELD_DISABLED", "1")
        monkeypatch.delenv("GENESIS_DREAM_CYCLE_LIVE", raising=False)
        runtime = _scheduled_runtime(file_db, qdrant, monkeypatch)
        monkeypatch.setattr(
            "genesis.memory.dream_entity_scan.run_entity_resolution", _real_entity_resolution,
        )
        monkeypatch.setattr(dream_cycle, "MAX_BUCKET_SIZE", 2)
        monkeypatch.setattr(dream_entity_scan, "DEDUP_CHUNK_SIZE", 2)
        held = []
        real_renew = runtime.renew_heavy_workload

        def renew_after_fifty_minutes(label, *, until):
            runtime._heavy_workload_since -= timedelta(minutes=50)
            real_renew(label, until=until)
            held.append(runtime.heavy_workload)

        monkeypatch.setattr(runtime, "renew_heavy_workload", renew_after_fifty_minutes)
        observed = AsyncMock()
        monkeypatch.setattr("genesis.db.crud.observations.create", observed)

        await run_dream_cycle()

        assert held == ["dream_cycle"] * 6  # 3 clustering chunks, 3 entity chunks
        assert "restart protection renewed 6 times, last " in observed.call_args.kwargs["content"]
        assert runtime.heavy_workload is None  # cleared when the run ended
        health = runtime.job_health["dream_cycle"]
        assert health["consecutive_failures"] == 0 and health.get("last_success")
    finally:
        qdrant.close()

