"""The Claude Code sessions' shared task cap: read from the server's own cgroup
path, noted as a 'high' observation (never a page) near the cap."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from genesis.awareness import loop


def _tree(tmp_path, current: str, cap: str):
    root = tmp_path / "cg"
    manager = "/user.slice/user-1000.slice/user@1000.service"
    sessions = root / manager.lstrip("/") / "genesis.slice"
    sessions.mkdir(parents=True)
    (sessions / "pids.current").write_text(current + "\n")
    (sessions / "pids.max").write_text(cap + "\n")
    proc = tmp_path / "cgroup"
    proc.write_text(f"0::{manager}/app.slice/genesis-server.service\n")
    return str(proc), str(root)


def test_reads_the_sessions_slice_beside_the_servers_app_slice(tmp_path):
    proc, root = _tree(tmp_path, "1650", "1800")
    assert loop._sessions_budget(proc, root) == (1650, 1800)
    manager = "user.slice/user-1000.slice/user@1000.service"
    assert loop._sessions_slice_dir(proc, root) == tmp_path / "cg" / manager / "genesis.slice"


@pytest.mark.parametrize(
    "case",
    ["uncapped", "no_user_manager", "missing"],
)
def test_no_reading_without_a_finite_cap_under_a_user_manager(tmp_path, case):
    proc, root = _tree(tmp_path, "10", "max" if case == "uncapped" else "1800")
    if case == "no_user_manager":
        (tmp_path / "cgroup").write_text("0::/system.slice/genesis-server.service\n")
    if case == "missing":
        root = str(tmp_path / "elsewhere")
    assert loop._sessions_budget(proc, root) is None


@pytest.fixture()
def created(monkeypatch):
    from genesis.db.crud import observations

    mock = AsyncMock()
    monkeypatch.setattr(observations, "create", mock)
    monkeypatch.setattr(observations, "has_unresolved_matching", AsyncMock(return_value=False))
    monkeypatch.setattr(observations, "resolve_by_source_and_type", AsyncMock(return_value=0))
    monkeypatch.setattr(observations, "refresh_open_expiry", AsyncMock(return_value=0))
    monkeypatch.setattr(loop, "_last_sessions_alert", 0.0)
    monkeypatch.setattr(loop, "_last_sessions_refresh", 0.0)
    # No live cgroup walk from a test: no slice directory means no breakdown.
    monkeypatch.setattr(loop, "_sessions_slice_dir", lambda *a, **k: None)
    clock = [1000.0]
    monkeypatch.setattr(loop, "_pid_clock", lambda: clock[0])
    return mock, clock


@pytest.mark.asyncio()
async def test_near_the_cap_writes_one_high_observation_an_hour(created):
    mock, clock = created
    await loop._check_sessions_budget(object(), (1650, 1800))
    assert mock.await_count == 1
    kwargs = mock.await_args.kwargs
    assert kwargs["priority"] == "high"
    assert "1650/1800" in kwargs["content"] and "run outside this cap" in kwargs["content"]
    # Its own source: the user slice's healthy-tick resolve must not close it.
    assert kwargs["source"] == "sessions_budget_monitor"
    clock[0] += 60
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert mock.await_count == 1  # within the hour
    clock[0] += 3600
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert mock.await_count == 2


@pytest.mark.asyncio()
async def test_below_the_line_or_without_a_reading_writes_nothing(created, monkeypatch):
    mock, _ = created
    await loop._check_sessions_budget(object(), (1500, 1800))
    monkeypatch.setattr(loop, "_sessions_budget", lambda: None)
    await loop._check_sessions_budget(object())
    assert mock.await_count == 0


@pytest.mark.asyncio()
async def test_no_database_spends_no_cooldown(created):
    """With no database the note cannot be written, so the hour is not spent."""
    mock, _ = created
    await loop._check_sessions_budget(None, (1700, 1800))
    assert mock.await_count == 0 and loop._last_sessions_alert == 0.0
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert mock.await_count == 1


@pytest.mark.asyncio()
async def test_an_open_note_resolves_below_eighty_percent(created, monkeypatch):
    """Back under 80% of the cap, an open note is resolved under its own source
    and the next crossing may note again at once; 80-90% neither writes nor resolves."""
    from genesis.db.crud import observations

    mock, _ = created
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert mock.await_count == 1
    observations.has_unresolved_matching.return_value = True
    await loop._check_sessions_budget(object(), (1500, 1800))  # 83%: hold
    observations.resolve_by_source_and_type.assert_not_awaited()
    await loop._check_sessions_budget(object(), (1400, 1800))  # 78%: resolve
    observations.resolve_by_source_and_type.assert_awaited_once()
    assert (
        observations.resolve_by_source_and_type.await_args.kwargs["source"]
        == "sessions_budget_monitor"
    )
    observations.has_unresolved_matching.return_value = False  # the note is now resolved
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert mock.await_count == 2


def test_the_pid_alert_no_longer_claims_memory_is_fine():
    import inspect

    assert "memory/CPU/disk are fine" not in inspect.getsource(loop._check_pid_budget)


@pytest.mark.asyncio()
async def test_an_open_note_is_not_written_again(created):
    """While a note for this episode is still open, a full cap writes no new row."""
    from genesis.db.crud import observations

    mock, clock = created
    observations.has_unresolved_matching.return_value = True
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert mock.await_count == 0


@pytest.mark.asyncio()
async def test_the_open_note_is_kept_alive_hourly_while_at_or_over_eighty_percent(created):
    """An `infrastructure_alert` row expires after three days. A cap that never
    eased must not be noted a second time, so the open row's expiry is restarted,
    at most once an hour, in the hold band as well as over the line."""
    from genesis.db.crud import observations

    mock, clock = created
    refresh = observations.refresh_open_expiry
    await loop._check_sessions_budget(object(), (1500, 1800))  # 83%: hold band
    assert refresh.await_count == 1
    kwargs = refresh.await_args.kwargs
    assert set(kwargs) == {"source", "type", "content_hash", "content"}
    assert kwargs["source"] == "sessions_budget_monitor" and kwargs["type"] == "infrastructure_alert"
    assert kwargs["content_hash"] == loop._SESSIONS_HASH
    assert "1500/1800" in kwargs["content"]  # the refreshed row shows the current reading
    clock[0] += 600
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert refresh.await_count == 1  # within the hour
    # The note is written under the identity the refresh looks for.
    assert mock.await_count == 1
    assert mock.await_args.kwargs["content_hash"] == loop._SESSIONS_HASH
    clock[0] += 3600
    await loop._check_sessions_budget(object(), (1500, 1800))
    assert refresh.await_count == 2
    clock[0] += 3600
    await loop._check_sessions_budget(object(), (1400, 1800))  # 78%: resolves, no refresh
    assert refresh.await_count == 2


@pytest.mark.asyncio()
async def test_a_failed_refresh_does_not_stop_the_note(created):
    from genesis.db.crud import observations

    mock, _ = created
    observations.refresh_open_expiry.side_effect = RuntimeError("database is locked")
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert mock.await_count == 1


@pytest.mark.asyncio()
async def test_the_refresh_reaches_the_open_row_in_a_real_database(db, monkeypatch):
    """End to end on a real store: the note the check writes is the row its own
    refresh then finds, and its expiry moves forward."""
    monkeypatch.setattr(loop, "_sessions_slice_dir", lambda: None)
    monkeypatch.setattr(loop, "_last_sessions_alert", 0.0)
    monkeypatch.setattr(loop, "_last_sessions_refresh", 0.0)
    clock = [1000.0]
    monkeypatch.setattr(loop, "_pid_clock", lambda: clock[0])
    await loop._check_sessions_budget(db, (1700, 1800))
    cur = await db.execute(
        "SELECT id, expires_at FROM observations WHERE source = 'sessions_budget_monitor' AND resolved = 0"
    )
    rows = await cur.fetchall()
    assert len(rows) == 1
    oid, first_expiry = rows[0][0], rows[0][1]
    await db.execute("UPDATE observations SET expires_at = '2026-01-01T00:00:00+00:00' WHERE id = ?", (oid,))
    await db.commit()
    clock[0] += 3600
    await loop._check_sessions_budget(db, (1500, 1800))  # hold band, an hour on
    cur = await db.execute("SELECT expires_at, content FROM observations WHERE id = ?", (oid,))
    expires_at, content = await cur.fetchone()
    assert expires_at >= first_expiry
    assert "1500/1800" in content and "1700/1800" not in content
    cur = await db.execute("SELECT COUNT(*) FROM observations WHERE source = 'sessions_budget_monitor'")
    assert (await cur.fetchone())[0] == 1  # still one row for the episode


@pytest.fixture()
def holders(created, monkeypatch, tmp_path):
    """The sessions' slice has a directory, and its breakdown names who holds it."""
    from genesis.observability import pid_breakdown

    calls = []
    monkeypatch.setattr(loop, "_sessions_slice_dir", lambda: tmp_path / "genesis.slice")

    def snapshot_for(budget):
        calls.append(budget)
        return {
            "text": "Top task holders: claude (pid 42, genesis-slot-1.scope): 300 tasks in 9 procs.",
            "file": "/snapshots/one.json",
        }

    monkeypatch.setattr(pid_breakdown, "snapshot_for", snapshot_for)
    return calls


@pytest.mark.asyncio()
async def test_the_note_names_who_holds_the_sessions_tasks(created, holders, tmp_path):
    """When the sessions fill their cap the user slice reads healthy, so the PID
    alert takes no breakdown; the note itself names the top holders, as the PID
    alert does, from a breakdown of the sessions' own slice."""
    from genesis.db.crud import observations

    mock, _ = created
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert holders and holders[0]["path"] == str(tmp_path / "genesis.slice")
    assert holders[0]["scope"] == "genesis.slice"
    assert (holders[0]["current"], holders[0]["max"]) == (1700, 1800)
    content = mock.await_args.kwargs["content"]
    assert "1700/1800" in content
    assert "Top task holders: claude (pid 42" in content
    assert "Full breakdown: /snapshots/one.json" in content
    # The hourly refresh rewrites the open note's text, holders included.
    assert "Top task holders" in observations.refresh_open_expiry.await_args.kwargs["content"]


@pytest.mark.asyncio()
async def test_no_breakdown_is_taken_when_nothing_is_written(created, holders):
    """Within the hour, with the refresh done and the note written, the tick
    writes nothing, so it walks no cgroup either."""
    _, clock = created
    await loop._check_sessions_budget(object(), (1700, 1800))
    taken = len(holders)
    clock[0] += 60
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert len(holders) == taken


@pytest.mark.asyncio()
async def test_a_failed_breakdown_still_writes_the_note(created, monkeypatch, tmp_path):
    from genesis.observability import pid_breakdown

    mock, _ = created
    monkeypatch.setattr(loop, "_sessions_slice_dir", lambda: tmp_path / "genesis.slice")
    monkeypatch.setattr(pid_breakdown, "snapshot_for", lambda budget: None)
    await loop._check_sessions_budget(object(), (1700, 1800))
    content = mock.await_args.kwargs["content"]
    assert "1700/1800" in content and "Top task holders" not in content


@pytest.mark.asyncio()
async def test_a_failed_refresh_is_retried_on_the_next_tick(created):
    """The hour is spent only by a refresh that succeeded: a failed one would
    otherwise leave the note's text and expiry stale for an hour."""
    from genesis.db.crud import observations

    _, clock = created
    refresh = observations.refresh_open_expiry
    refresh.side_effect = RuntimeError("database is locked")
    await loop._check_sessions_budget(object(), (1500, 1800))
    assert refresh.await_count == 1
    refresh.side_effect = None
    clock[0] += 60
    await loop._check_sessions_budget(object(), (1500, 1800))
    assert refresh.await_count == 2  # retried, not held for the hour
    clock[0] += 60
    await loop._check_sessions_budget(object(), (1500, 1800))
    assert refresh.await_count == 2  # succeeded: now within the hour


@pytest.mark.asyncio()
async def test_a_failed_note_write_is_retried_on_the_next_tick(created):
    """The hour is spent only by a note that was found or written: a failed
    write would otherwise hide the warning for up to an hour."""
    from genesis.db.crud import observations

    mock, clock = created
    create = observations.create
    create.side_effect = RuntimeError("database is locked")
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert create.await_count == 1
    assert loop._last_sessions_alert == 0.0
    create.side_effect = None
    clock[0] += 60
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert create.await_count == 2  # retried, not held for the hour
    clock[0] += 60
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert create.await_count == 2  # succeeded: now within the hour


@pytest.mark.asyncio()
async def test_a_failed_open_note_lookup_is_retried_on_the_next_tick(created):
    """A lookup that raises has not found the open note, so the hour is not
    spent on it either: the next tick looks again."""
    from genesis.db.crud import observations

    mock, clock = created
    lookup = observations.has_unresolved_matching
    lookup.side_effect = RuntimeError("database is locked")
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert lookup.await_count == 1
    assert mock.await_count == 0
    assert loop._last_sessions_alert == 0.0
    lookup.side_effect = None
    clock[0] += 60
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert lookup.await_count == 2  # retried, not held for the hour
    assert mock.await_count == 1


@pytest.mark.asyncio()
async def test_an_open_note_spends_the_hour(created):
    """Finding the open note is the outcome the hour is for: the next ticks
    inside it neither look again nor write."""
    from genesis.db.crud import observations

    mock, clock = created
    lookup = observations.has_unresolved_matching
    lookup.return_value = True
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert lookup.await_count == 1
    clock[0] += 60
    await loop._check_sessions_budget(object(), (1700, 1800))
    assert lookup.await_count == 1  # within the hour
    assert mock.await_count == 0


@pytest.mark.asyncio()
async def test_a_breakdown_that_raises_still_writes_the_note(created, monkeypatch, tmp_path):
    from genesis.observability import pid_breakdown

    mock, _ = created
    monkeypatch.setattr(loop, "_sessions_slice_dir", lambda *a, **k: tmp_path / "genesis.slice")

    def boom(budget):
        raise OSError("cgroup gone")

    monkeypatch.setattr(pid_breakdown, "snapshot_for", boom)
    await loop._check_sessions_budget(object(), (1700, 1800))
    content = mock.await_args.kwargs["content"]
    assert "1700/1800" in content and "Top task holders" not in content


def test_an_unreadable_cgroup_file_reads_as_no_slice(tmp_path):
    proc = tmp_path / "cgroup"
    proc.write_bytes(b"0::/user.slice/user-1000.slice/user@1000.service/\xff\n")
    assert loop._sessions_slice_dir(str(proc), str(tmp_path)) is None
    assert loop._sessions_budget(str(proc), str(tmp_path)) is None
