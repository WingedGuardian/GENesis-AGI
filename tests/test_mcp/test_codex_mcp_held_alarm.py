"""``infra:codex_mcp_held``: MCP servers held by a shared Codex app-server.

The alarm fires when the stop tool's own scan totals at least
``codex_mcp_stop.propose_at_mb``, so the Sentinel proposes ``codex_mcp_stop``
before container memory is high (#4302). It reads ``scan()``, so the alarm and
the remedy count the same groups.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.mcp import health_mcp
from genesis.mcp.health import errors
from genesis.observability.provider_activity import ProviderActivityTracker
from genesis.sentinel import codex_mcp_stop
from genesis.sentinel.codex_mcp_stop import Group, Scan

_ALARM = "infra:codex_mcp_held"
# The shipped seam, taken at import: conftest swaps it for an empty scan around
# every test, so a test that checks what it asks the scan for needs this one.
_REAL_SCAN = errors._codex_mcp_scan


@pytest.fixture()
def health(monkeypatch):
    monkeypatch.setattr(health_mcp, "_activity_tracker", ProviderActivityTracker())
    service = MagicMock()
    service.snapshot = AsyncMock(
        return_value={
            "call_sites": {},
            "queues": {},
            "cc_sessions": {},
            "infrastructure": {},
            "services": {},
            "awareness": {},
        }
    )
    # No database unless a test asks for the alert row (`alert_row`): the hold
    # band then reads "not firing" without passing through a failed row read.
    service._db = None
    monkeypatch.setattr(health_mcp, "_service", service)
    monkeypatch.setattr(
        codex_mcp_stop, "load_mode", lambda path=None: codex_mcp_stop.MODE_PROPOSE_ONLY
    )
    monkeypatch.setattr(codex_mcp_stop, "load_propose_at_mb", lambda path=None: 4096)
    monkeypatch.setattr(
        codex_mcp_stop, "load_clear_below_mb", lambda threshold, path=None: int(threshold * 0.8)
    )
    calls = []

    def set_scan(
        groups_mb, *, app_servers=(1,), uncertain=(), inexact=(), raises=False, reset_cache=True
    ):
        def fake():
            calls.append(1)
            if raises:
                raise OSError("proc gone")
            return Scan(
                app_servers=list(app_servers),
                groups=[
                    # RAM+swap counts shared pages once per process: make it
                    # twice the proportional figure, so a test can tell which
                    # one the alarm read.
                    Group(pgid=100 + i, starttime=1, cmd="python", rss_kb=2 * mb * 1024, pss_kb=mb * 1024)
                    for i, mb in enumerate(groups_mb)
                ],
                uncertain=list(uncertain),
                inexact=list(inexact),
            )

        monkeypatch.setattr(errors, "_codex_mcp_scan", fake)
        if reset_cache:
            monkeypatch.setattr(errors, "_codex_mcp_cache", None)

    return set_scan, calls


@pytest.fixture()
def alert_row(monkeypatch, health):
    """The durable `alert_events` row for this alarm, as the hold reads it.
    ``open`` is its state, ``reads`` counts the lookups, ``fail`` makes one raise.
    It also gives the health service a database, so `_compute_alerts` reads the row."""
    from genesis.db.crud import alert_events

    monkeypatch.setattr(health_mcp._service, "_db", object())
    row = {"open": False, "reads": 0, "fail": False}

    async def list_open(db):
        row["reads"] += 1
        if row["fail"]:
            raise RuntimeError("database is locked")
        return [{"alert_id": "infra:other"}] + ([{"alert_id": _ALARM}] if row["open"] else [])

    monkeypatch.setattr(alert_events, "list_open", list_open)
    return row


async def _tick(row) -> bool:
    """One awareness tick: compute the alerts, then keep the durable row the way
    its writer does (opened while firing, kept while unknown, resolved once absent)."""
    unknown: set[str] = set()
    _alerts, ids = await errors._compute_alerts(queue_unknown_ids=unknown)
    if _ALARM in ids:
        row["open"] = True
    elif _ALARM not in unknown:
        row["open"] = False
    return _ALARM in ids


async def _alarm():
    alerts, ids = await errors._compute_alerts()
    hits = [a for a in alerts if a["id"] == _ALARM]
    assert (_ALARM in ids) == bool(hits)
    return hits[0] if hits else None


@pytest.mark.asyncio
async def test_fires_at_the_threshold_as_a_warning(health):
    set_scan, _ = health
    set_scan([2048, 2048])
    alarm = await _alarm()
    assert alarm is not None and alarm["severity"] == "WARNING"
    assert "2 MCP server group(s), 4096 MB proportional (8192 MB RAM+swap" in alarm["message"]
    assert "alarm at 4096 MB, clears below 3276 MB" in alarm["message"]
    assert "codex_mcp_stop" in alarm["message"]


@pytest.mark.asyncio
async def test_silent_just_below_the_threshold(health):
    set_scan, _ = health
    set_scan([2048, 2047])
    assert await _alarm() is None


@pytest.mark.asyncio
async def test_silent_with_no_app_server_groups(health):
    set_scan, _ = health
    set_scan([], app_servers=())
    assert await _alarm() is None


@pytest.mark.asyncio
async def test_lever_off_never_scans(health, monkeypatch):
    set_scan, calls = health
    set_scan([5000])
    monkeypatch.setattr(codex_mcp_stop, "load_mode", lambda path=None: codex_mcp_stop.MODE_OFF)
    assert await _alarm() is None
    assert calls == []


@pytest.mark.asyncio
async def test_threshold_off_never_scans(health, monkeypatch):
    set_scan, calls = health
    set_scan([5000])
    monkeypatch.setattr(codex_mcp_stop, "load_propose_at_mb", lambda path=None: None)
    assert await _alarm() is None
    assert calls == []


@pytest.mark.asyncio
async def test_scan_is_cached_for_a_minute(health, monkeypatch):
    set_scan, calls = health
    set_scan([5000])
    assert await _alarm() is not None
    assert await _alarm() is not None
    assert len(calls) == 1, "second call inside the TTL reuses the scan"
    stamp, held = errors._codex_mcp_cache
    monkeypatch.setattr(errors, "_codex_mcp_cache", (stamp - errors._CODEX_MCP_TTL_S, held))
    await _alarm()
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_a_raising_scan_logs_once_and_emits_nothing(health, caplog, monkeypatch):
    set_scan, _ = health
    set_scan([], raises=True)
    with caplog.at_level(logging.ERROR, logger="genesis.mcp.health.errors"):
        assert await _alarm() is None
        monkeypatch.setattr(errors, "_codex_mcp_cache", None)
        assert await _alarm() is None
    assert caplog.text.count("scan raised") == 1


async def _state() -> str:
    """'firing', 'unknown' (absent but in the unknown-id channel) or 'clear'."""
    unknown: set[str] = set()
    alerts, ids = await errors._compute_alerts(queue_unknown_ids=unknown)
    if _ALARM in ids:
        assert any(a["id"] == _ALARM for a in alerts)
        return "firing"
    return "unknown" if _ALARM in unknown else "clear"


def _expire(monkeypatch):
    stamp, reading = errors._codex_mcp_cache
    monkeypatch.setattr(errors, "_codex_mcp_cache", (stamp - errors._CODEX_MCP_TTL_S, reading))


@pytest.mark.asyncio
async def test_a_failed_refresh_reads_unknown_not_cleared(health, monkeypatch):
    """A read error is no evidence the groups are gone: the alarm is unknown,
    so neither the durable row nor a pending approval reads it as cleared."""
    set_scan, _ = health
    set_scan([5000])
    assert await _state() == "firing"
    _expire(monkeypatch)
    set_scan([], raises=True, reset_cache=False)
    assert await _state() == "unknown"


@pytest.mark.asyncio
async def test_an_all_uncertain_refresh_reads_unknown(health, monkeypatch):
    set_scan, _ = health
    set_scan([5000])
    assert await _state() == "firing"
    _expire(monkeypatch)
    set_scan([], uncertain=["777 python (descriptors unreadable)"], reset_cache=False)
    assert await _state() == "unknown"


@pytest.mark.asyncio
async def test_a_blind_first_scan_after_a_restart_is_unknown(health):
    """Audit F3: no earlier reading in this process, and the first scan is
    blind. That must not read as cleared."""
    set_scan, _ = health
    set_scan([], uncertain=["101 python (descriptors unreadable)"])
    assert await _state() == "unknown"


@pytest.mark.asyncio
async def test_a_partial_refresh_below_the_threshold_is_unknown(health, monkeypatch):
    """Two app-servers, one now unreadable: the readable one's small group is a
    lower bound, not evidence the other's memory was released."""
    set_scan, _ = health
    set_scan([5000], app_servers=(1, 2))
    assert await _state() == "firing"
    _expire(monkeypatch)
    set_scan(
        [512],
        app_servers=(1, 2),
        uncertain=["app-server 2 (descriptors unreadable)"],
        reset_cache=False,
    )
    assert await _state() == "unknown"


@pytest.mark.asyncio
async def test_a_partial_refresh_past_the_threshold_fires(health):
    """A lower bound past the threshold is proof on its own."""
    set_scan, _ = health
    set_scan([5000], app_servers=(1, 2), uncertain=["app-server 2 (descriptors unreadable)"])
    assert await _state() == "firing"


@pytest.mark.asyncio
async def test_no_old_figure_outlives_a_complete_reading(health, monkeypatch):
    """Audit F2: nothing is retained. Unknown for as long as the scan is
    partial, then the first complete reading decides, here a clear one."""
    set_scan, _ = health
    set_scan([5000], app_servers=(1, 2))
    assert await _state() == "firing"
    for _ in range(3):
        _expire(monkeypatch)
        set_scan(
            [100],
            app_servers=(1, 2),
            uncertain=["app-server 2 (descriptors unreadable)"],
            reset_cache=False,
        )
        assert await _state() == "unknown"
    _expire(monkeypatch)
    set_scan([100], app_servers=(1, 2), reset_cache=False)
    assert await _state() == "clear"


@pytest.mark.asyncio
async def test_a_complete_refresh_below_the_threshold_clears(health, monkeypatch):
    """Control: with nothing unreadable, a lower reading is a real clearance."""
    set_scan, _ = health
    set_scan([5000])
    assert await _state() == "firing"
    _expire(monkeypatch)
    set_scan([512], reset_cache=False)
    assert await _state() == "clear"


@pytest.mark.asyncio
async def test_the_read_path_reports_the_unknown_id(health):
    """The Sentinel reads `_impl_health_alerts`: the unknown id must reach it."""
    set_scan, _ = health
    set_scan([], uncertain=["101 python (descriptors unreadable)"])
    unknown: set[str] = set()
    alerts = await errors._impl_health_alerts(active_only=True, unknown_ids=unknown)
    assert _ALARM in unknown
    assert not any(a["id"] == _ALARM for a in alerts)


@pytest.mark.asyncio
async def test_overlapping_callers_share_one_scan(health):
    import asyncio

    set_scan, calls = health
    set_scan([5000])
    results = await asyncio.gather(*(errors._codex_mcp_held() for _ in range(5)))
    assert all(r is not None for r in results)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_unclassifiable_children_with_no_group_log_blindness(health, caplog):
    set_scan, _ = health
    set_scan([], uncertain=["101 python (descriptors unreadable)"])
    with caplog.at_level(logging.ERROR, logger="genesis.mcp.health.errors"):
        assert await _alarm() is None
    assert "may be blind" in caplog.text


@pytest.mark.asyncio
async def test_sized_by_proportional_memory_not_ram_swap(health):
    # 4000 MB proportional, 8000 MB of RAM+swap: under the line in the measure
    # the alarm uses, so silent although RAM+swap is far over it.
    set_scan, _ = health
    set_scan([2000, 2000])
    assert await _alarm() is None


@pytest.mark.asyncio
async def test_once_firing_it_holds_until_below_the_clear_level(health, alert_row):
    set_scan, _ = health
    set_scan([4096])
    assert await _tick(alert_row) is True
    # Under the line but over 80% of it (3276): still firing, one alarm.
    set_scan([3500])
    assert await _tick(alert_row) is True
    set_scan([3277])
    assert await _tick(alert_row) is True
    # Below the clear level: clears, and the writer resolves the row.
    set_scan([3275])
    assert await _tick(alert_row) is False
    assert alert_row["open"] is False
    # Clear again: back over the clear level but under the line stays silent.
    set_scan([3500])
    assert await _tick(alert_row) is False
    set_scan([4096])
    assert await _tick(alert_row) is True


@pytest.mark.asyncio
async def test_an_unreadable_scan_while_firing_is_unknown_and_keeps_it_firing(health, alert_row):
    set_scan, _ = health
    set_scan([4096])
    assert await _tick(alert_row) is True
    # Below the clear level but incomplete: unknown, not a clearance, so the
    # writer keeps the row open.
    set_scan([1000], uncertain=["pid 999 (unreadable)"])
    assert await _tick(alert_row) is False
    assert alert_row["open"] is True
    # The next complete reading in the hold band still fires.
    set_scan([3500])
    assert await _tick(alert_row) is True


@pytest.mark.asyncio
async def test_the_row_is_read_only_inside_the_hold_band(health, alert_row):
    """Over the line, under the clear level, or with nothing held, the row cannot
    change the answer: no lookup. (`_compute_alerts` reads the open rows once
    more for its durations, so the alarm's own function is called here.)"""
    set_scan, _ = health
    for reading in ([5000], [1000], []):
        set_scan(reading)
        await errors._codex_mcp_held(object())
    assert alert_row["reads"] == 0
    set_scan([3500])
    assert await errors._codex_mcp_held(object()) is None
    assert alert_row["reads"] == 1


# --- the threshold loader ----------------------------------------------------


@pytest.mark.parametrize(
    "body,expected",
    [
        ("codex_mcp_stop:\n  mode: propose_only\n", codex_mcp_stop.DEFAULT_PROPOSE_AT_MB),
        ("", codex_mcp_stop.DEFAULT_PROPOSE_AT_MB),
        ("codex_mcp_stop:\n  propose_at_mb: 2048\n", 2048),
        ("codex_mcp_stop:\n  propose_at_mb: 0\n", None),
        ("codex_mcp_stop:\n  propose_at_mb: -5\n", None),
        ("codex_mcp_stop:\n  propose_at_mb: lots\n", None),
        ("codex_mcp_stop:\n  propose_at_mb: true\n", None),
        ("codex_mcp_stop: [\n", None),
    ],
)
def test_load_propose_at_mb(tmp_path, body, expected):
    cfg = tmp_path / "sentinel.yaml"
    cfg.write_text(body)
    assert codex_mcp_stop.load_propose_at_mb(cfg) == expected


def test_a_bad_threshold_warns_once(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(codex_mcp_stop, "_WARNED_ONCE", set())
    cfg = tmp_path / "sentinel.yaml"
    cfg.write_text("codex_mcp_stop:\n  propose_at_mb: -1\n")
    with caplog.at_level(logging.WARNING, logger=codex_mcp_stop.logger.name):
        for _ in range(5):
            assert codex_mcp_stop.load_propose_at_mb(cfg) is None
    assert caplog.text.count("not a positive integer") == 1


def test_a_broken_config_warns_once_across_mode_reads(tmp_path, caplog, monkeypatch):
    """load_mode runs first on every health computation; a broken overlay must
    not log a traceback every time."""
    monkeypatch.setattr(codex_mcp_stop, "_WARNED_ONCE", set())
    cfg = tmp_path / "sentinel.yaml"
    cfg.write_text("codex_mcp_stop: [\n")
    with caplog.at_level(logging.WARNING, logger=codex_mcp_stop.logger.name):
        for _ in range(5):
            assert codex_mcp_stop.load_mode(cfg) == codex_mcp_stop.MODE_OFF
    assert caplog.text.count("Failed to load") == 1


def test_local_overlay_overrides_the_threshold(tmp_path):
    cfg = tmp_path / "sentinel.yaml"
    cfg.write_text("codex_mcp_stop:\n  propose_at_mb: 4096\n")
    (tmp_path / "sentinel.local.yaml").write_text("codex_mcp_stop:\n  propose_at_mb: 1024\n")
    assert codex_mcp_stop.load_propose_at_mb(cfg) == 1024


@pytest.mark.parametrize(
    "body,expected",
    [
        ("codex_mcp_stop:\n  propose_at_mb: 3000\n", 2400),
        ("codex_mcp_stop:\n  clear_below_mb: 2000\n", 2000),
        ("codex_mcp_stop:\n  clear_below_mb: 3000\n", 2400),
        ("codex_mcp_stop:\n  clear_below_mb: 4000\n", 2400),
        ("codex_mcp_stop:\n  clear_below_mb: 0\n", 2400),
        ("codex_mcp_stop:\n  clear_below_mb: lots\n", 2400),
        ("codex_mcp_stop:\n  clear_below_mb: true\n", 2400),
        ("codex_mcp_stop: [\n", 2400),
    ],
)
def test_load_clear_below_mb(tmp_path, body, expected):
    """80% of the line unless a positive integer below the line is set."""
    cfg = tmp_path / "sentinel.yaml"
    cfg.write_text(body)
    assert codex_mcp_stop.load_clear_below_mb(3000, cfg) == expected


def test_the_shipped_line_is_the_owner_scaled_3000():
    assert codex_mcp_stop.DEFAULT_PROPOSE_AT_MB == 3000
    assert codex_mcp_stop.load_propose_at_mb() == 3000


# --- the hold across a restart, and in a process that does not write the row -----


@pytest.mark.asyncio
async def test_a_fresh_process_keeps_holding_while_the_alert_row_is_open(health, alert_row):
    """A restart inside the hold band (under the line, over the clear level)
    must not clear the alarm: nothing is remembered in the process, the durable
    open row says it was firing."""
    set_scan, _ = health
    alert_row["open"] = True
    set_scan([3500])
    assert await _alarm() is not None


@pytest.mark.asyncio
async def test_with_no_open_row_the_hold_band_is_silent(health, alert_row):
    set_scan, _ = health
    set_scan([3500])
    assert await _alarm() is None


@pytest.mark.asyncio
async def test_a_reader_process_follows_the_row_not_its_own_past(health, alert_row):
    """The health MCP process computes this alarm without writing the row. Once
    the writer has resolved it, a reading back in the band is not firing there
    either, whatever that process saw earlier."""
    set_scan, _ = health
    set_scan([4096])
    assert await _alarm() is not None  # seen firing in this process
    alert_row["open"] = False  # the writer cleared it meanwhile
    set_scan([3500])
    assert await _alarm() is None


@pytest.mark.asyncio
async def test_a_failed_row_read_in_the_hold_band_is_unknown_and_warns_once(health, alert_row, caplog):
    """A busy database must not read as "was not firing": that would clear the
    alarm and cancel the Sentinel request parked on it."""
    set_scan, _ = health
    alert_row["open"] = True
    alert_row["fail"] = True
    with caplog.at_level(logging.WARNING, logger=errors.logger.name):
        set_scan([3500])
        assert await errors._codex_mcp_held(object()) == errors.CODEX_MCP_UNKNOWN
        set_scan([3500])
        assert await errors._codex_mcp_held(object()) == errors.CODEX_MCP_UNKNOWN
        # Over the line it still fires: the row is not needed there.
        set_scan([4096])
        assert await errors._codex_mcp_held(object()) is not None
    assert caplog.text.count("the open alert row could not be read") == 1
    # Through the tick: unknown, so the writer keeps the row open.
    set_scan([3500])
    assert await _tick(alert_row) is False
    assert alert_row["open"] is True
    # The next readable row still holds.
    alert_row["fail"] = False
    set_scan([3500])
    assert await _tick(alert_row) is True


@pytest.mark.asyncio
async def test_an_incomplete_reading_in_the_hold_band_fires_while_the_row_is_open(health, alert_row):
    """What the scan could read is a lower bound, so inside the band an
    incomplete reading still holds; with no open row it is unknown."""
    set_scan, _ = health
    set_scan([3500], uncertain=["pid 999 (unreadable)"])
    assert await errors._codex_mcp_held(object()) == errors.CODEX_MCP_UNKNOWN
    alert_row["open"] = True
    set_scan([3500], uncertain=["pid 999 (unreadable)"])
    assert await _tick(alert_row) is True


@pytest.mark.asyncio
async def test_the_message_names_members_counted_at_ram_swap(health):
    set_scan, _ = health
    set_scan([4096], inexact=["python (member 7: stand-in)", "node (member 8: stand-in)"])
    alarm = await _alarm()
    assert "clears below 3276 MB). 2 member(s) counted at RAM+swap. Remedy:" in alarm["message"]
    set_scan([4096])
    alarm = await _alarm()
    assert "counted at RAM+swap" not in alarm["message"]


@pytest.mark.asyncio
async def test_without_a_database_the_alarm_uses_the_full_line(health, alert_row):
    set_scan, _ = health
    alert_row["open"] = True
    set_scan([3500])
    assert await errors._codex_mcp_held(None) is None
    assert alert_row["reads"] == 0


@pytest.mark.asyncio
async def test_a_scan_with_no_proportional_figures_is_unknown_not_clear(health, monkeypatch):
    """Groups that hold RAM+swap but report no proportional memory came from a
    scan made without it: that must never read as 'nothing held'."""

    def fake():
        return Scan(app_servers=[1], groups=[Group(pgid=101, starttime=1, cmd="python", rss_kb=5000 * 1024)])

    monkeypatch.setattr(errors, "_codex_mcp_scan", fake)
    monkeypatch.setattr(errors, "_codex_mcp_cache", None)
    assert await errors._codex_mcp_held() == errors.CODEX_MCP_UNKNOWN


def test_the_alarm_asks_the_scan_for_proportional_memory(monkeypatch):
    seen = {}

    def scan(**kwargs):
        seen.update(kwargs)
        return Scan()

    monkeypatch.setattr(codex_mcp_stop, "scan", scan)
    # The fixture's empty scan is a class from the stop tool's module.
    assert _REAL_SCAN.__module__ == errors.__name__
    _REAL_SCAN()
    assert seen == {"proportional": True}
