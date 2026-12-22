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
    monkeypatch.setattr(loop, "_last_sessions_alert", 0.0)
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
