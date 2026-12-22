"""Tests for the approval-gate effective-state alert.

``reconcile_gate_disable_alert`` (genesis.mcp.health.settings) keeps exactly one
open critical observation while ``manual_approval_required`` is EFFECTIVELY
false, whatever turned it off (the base YAML, its ``.local.yaml`` overlay, or
the env var), and resolves it once the gate is back on. The awareness tick calls
it through ``loop._check_approval_gate_disabled``, which must never break the
tick.
"""

from __future__ import annotations

from functools import partial

import pytest

from genesis.autonomy import cli_policy
from genesis.awareness import loop
from genesis.mcp.health import settings as settings_mod

SOURCE = "settings_guard"
TYPE = "infrastructure_alert"
_ENV = "GENESIS_AUTONOMOUS_CLI_APPROVAL_ENABLED"


@pytest.fixture
def policy_dir(tmp_path, monkeypatch):
    """A temp policy YAML with the user overlay dir redirected into tmp, so
    neither the repo config nor the live ~/.genesis overlay is read."""
    user_dir = tmp_path / "user_config"
    user_dir.mkdir()
    monkeypatch.setattr("genesis._config_overlay._user_config_dir", lambda: user_dir)
    monkeypatch.delenv(_ENV, raising=False)
    return tmp_path, user_dir


def _loader(path):
    return partial(cli_policy.load_autonomous_cli_policy, path)


async def _rows(db, *, resolved=None):
    sql = "SELECT * FROM observations WHERE source = ? AND type = ?"
    params: list = [SOURCE, TYPE]
    if resolved is not None:
        sql += " AND resolved = ?"
        params.append(1 if resolved else 0)
    cur = await db.execute(sql, params)
    return [dict(r) for r in await cur.fetchall()]


async def test_gate_off_in_base_yaml_raises_one_critical_alert(db, policy_dir):
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")

    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    rows = await _rows(db, resolved=False)
    assert len(rows) == 1
    assert rows[0]["priority"] == "critical"
    assert rows[0]["content_hash"] == settings_mod._GATE_DISABLE_ALERT_HASH
    assert "autonomous_cli_policy.yaml" in rows[0]["content"]


async def test_gate_off_in_local_overlay_raises_one_alert(db, policy_dir):
    tmp, user_dir = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: true\n")
    (user_dir / "autonomous_cli_policy.local.yaml").write_text(
        "manual_approval_required: false\n",
    )

    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    rows = await _rows(db, resolved=False)
    assert len(rows) == 1
    assert "or its .local.yaml" in rows[0]["content"]


async def test_gate_off_via_env_var_raises_one_alert(db, policy_dir, monkeypatch):
    # The env var decides only when no readable policy file sets the key; a
    # missing file is that case (source = env_defaults).
    tmp, _ = policy_dir
    monkeypatch.setenv(_ENV, "false")

    await settings_mod.reconcile_gate_disable_alert(
        db,
        policy_loader=_loader(tmp / "absent.yaml"),
    )

    rows = await _rows(db, resolved=False)
    assert len(rows) == 1
    assert _ENV in rows[0]["content"]


async def test_repeated_reconciles_keep_exactly_one_open_row(db, policy_dir):
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")

    for _ in range(4):
        await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    assert len(await _rows(db)) == 1
    assert len(await _rows(db, resolved=False)) == 1


async def test_gate_back_on_resolves_the_alert(db, policy_dir):
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    assert len(await _rows(db, resolved=False)) == 1

    cfg.write_text("manual_approval_required: true\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    assert await _rows(db, resolved=False) == []
    assert len(await _rows(db, resolved=True)) == 1

    # Off again after a resolve: a fresh alert, still exactly one open.
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    assert len(await _rows(db, resolved=False)) == 1


async def test_gate_on_leaves_other_settings_guard_rows_open(db, policy_dir):
    # The resolve is narrowed to the gate alert's hash, not every
    # settings_guard infrastructure_alert.
    from genesis.db.crud import observations

    await observations.create(
        db,
        id="other",
        source=SOURCE,
        type=TYPE,
        content="some other guard alert",
        priority="high",
        created_at="2026-12-22T00:00:00+00:00",
    )
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: true\n")

    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    assert [r["id"] for r in await _rows(db, resolved=False)] == ["other"]


async def test_policy_load_failure_raises_no_alert(db, caplog):
    def _boom():
        raise RuntimeError("policy unreadable")

    with caplog.at_level("WARNING", logger="genesis.mcp.health.settings"):
        await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_boom)

    assert await _rows(db) == []
    assert any("unreadable" in r.getMessage() for r in caplog.records)


async def test_policy_load_failure_does_not_resolve_an_open_alert(db, policy_dir):
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    def _boom():
        raise RuntimeError("policy unreadable")

    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_boom)

    assert len(await _rows(db, resolved=False)) == 1


async def test_shares_identity_with_the_settings_tool_writer(db, policy_dir, monkeypatch):
    """The confirmed-disable writer and the tick dedupe to one open row."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _same_db(_path):
        yield db

    monkeypatch.setattr("genesis.db.connection.get_raw_db", _same_db)
    await settings_mod.write_gate_disable_alert("test actor")

    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    assert len(await _rows(db, resolved=False)) == 1


async def test_owner_session_writer_and_tick_dedupe_to_one_row(db, policy_dir, monkeypatch):
    """An owner-attended MCP writer (GENESIS_SESSION_ORIGIN=owner) and the
    server tick (no session origin) still share one open row: the origin is
    pinned, so the dedupe's ``origin_class IS ?`` matches across them."""
    from contextlib import asynccontextmanager

    from genesis.memory.provenance import SESSION_ORIGIN_ENV

    @asynccontextmanager
    async def _same_db(_path):
        yield db

    monkeypatch.setattr("genesis.db.connection.get_raw_db", _same_db)
    monkeypatch.setenv(SESSION_ORIGIN_ENV, "owner")
    await settings_mod.write_gate_disable_alert("user via mcp settings_update")
    monkeypatch.delenv(SESSION_ORIGIN_ENV)

    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    rows = await _rows(db, resolved=False)
    assert len(rows) == 1
    assert rows[0]["origin_class"] == "first_party"


# ── Pages once per off period (no reminders while the gate stays off) ────


async def _backdate(db, row_id, *, days):
    """Age a row as if written ``days`` ago with the type's 3-day TTL."""
    from datetime import UTC, datetime, timedelta

    created = datetime.now(UTC) - timedelta(days=days)
    await db.execute(
        "UPDATE observations SET created_at = ?, expires_at = ?, surfaced_at = ? WHERE id = ?",
        (
            created.isoformat(),
            (created + timedelta(days=3)).isoformat(),
            created.isoformat(),
            row_id,
        ),
    )
    await db.commit()


async def test_open_alert_past_its_ttl_survives_the_sweep_and_is_not_redone(db, policy_dir):
    """An off period longer than the 3-day TTL: the tick keeps the one open,
    already-surfaced row alive, so the expiry sweep does not close it and no
    second (unsurfaced, re-paging) row is opened."""
    from genesis.db.crud import observations

    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    (row,) = await _rows(db, resolved=False)
    await _backdate(db, row["id"], days=4)

    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    await observations.resolve_expired(db)
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    all_rows = await _rows(db)
    assert [r["id"] for r in all_rows] == [row["id"]]
    assert all_rows[0]["resolved"] == 0
    assert all_rows[0]["surfaced_at"] is not None  # no new page owed
    unsurfaced = await observations.get_unsurfaced(db, priority_filter=("critical",))
    assert unsurfaced == []


async def test_outage_longer_than_the_ttl_reopens_the_same_paged_row(db, policy_dir):
    """The server was down past the 3-day TTL while the gate stayed off: the
    boot-time migration sweep closes the open row before any tick runs. The
    first tick reopens that already-paged row instead of paging a new one."""
    from datetime import UTC, datetime

    from genesis.db.crud import observations
    from genesis.db.schema._migrations import _migrate_add_columns

    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    (row,) = await _rows(db, resolved=False)
    await _backdate(db, row["id"], days=4)

    await _migrate_add_columns(db)  # the boot path's expiry sweep
    (swept,) = await _rows(db)
    assert swept["resolved"] == 1
    assert swept["resolution_notes"].startswith("auto-expired")

    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    all_rows = await _rows(db)
    assert [r["id"] for r in all_rows] == [row["id"]]
    assert all_rows[0]["resolved"] == 0
    assert all_rows[0]["surfaced_at"] is not None  # already paged
    assert all_rows[0]["expires_at"] > datetime.now(UTC).isoformat()
    assert await observations.get_unsurfaced(db, priority_filter=("critical",)) == []


async def test_gate_fixed_during_an_outage_then_off_again_pages_one_new_row(db, policy_dir):
    """The gate was turned back on while the server was down past the TTL: the
    boot sweep closed the row as auto-expired and no tick saw the gate off
    again before it came back on. The gate-on tick marks that period ended, so
    a later off period opens and pages a new row instead of reopening the old,
    already-paged one."""
    from genesis.db.crud import observations
    from genesis.db.schema._migrations import _migrate_add_columns

    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    (first,) = await _rows(db, resolved=False)
    await _backdate(db, first["id"], days=4)  # paged, then a long outage

    await _migrate_add_columns(db)  # boot sweep closes it as auto-expired
    cfg.write_text("manual_approval_required: true\n")  # fixed during the outage
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    (ended,) = await _rows(db, resolved=True)
    assert not ended["resolution_notes"].startswith("auto-expired")

    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    (new,) = await _rows(db, resolved=False)
    assert new["id"] != first["id"]
    unsurfaced = await observations.get_unsurfaced(db, priority_filter=("critical",))
    assert [r["id"] for r in unsurfaced] == [new["id"]]


async def test_mcp_reenable_after_a_ttl_close_ends_that_off_period(tmp_path, policy_dir, monkeypatch):
    """The settings tool re-enables the gate when the TTL already closed the
    row (no tick saw the gate on): the writer marks that off period ended, so
    a later off period pages a new row instead of reopening the old one."""
    import aiosqlite

    from genesis.db.crud import observations
    from genesis.db.schema import create_all_tables
    from genesis.db.schema._migrations import _migrate_add_columns

    db_path = tmp_path / "genesis.db"
    monkeypatch.setattr("genesis.env.genesis_db_path", lambda: db_path)
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"

    async with aiosqlite.connect(db_path) as conn:
        conn.row_factory = aiosqlite.Row
        await create_all_tables(conn)
        await conn.commit()
        cfg.write_text("manual_approval_required: false\n")
        await settings_mod.reconcile_gate_disable_alert(conn, policy_loader=_loader(cfg))
        (first,) = await _rows(conn, resolved=False)
        await _backdate(conn, first["id"], days=4)
        await _migrate_add_columns(conn)  # boot sweep: auto-expired

    await settings_mod.resolve_gate_disable_alert("test settings_update")

    async with aiosqlite.connect(db_path) as conn:
        conn.row_factory = aiosqlite.Row
        (ended,) = await _rows(conn, resolved=True)
        assert ended["resolution_notes"].startswith("gate re-enabled via test settings_update")
        await settings_mod.reconcile_gate_disable_alert(conn, policy_loader=_loader(cfg))
        (new,) = await _rows(conn, resolved=False)
        assert new["id"] != first["id"]
        unsurfaced = await observations.get_unsurfaced(conn, priority_filter=("critical",))
        assert [r["id"] for r in unsurfaced] == [new["id"]]


async def test_gate_on_then_off_again_after_a_paged_period_pages_one_new_row(db, policy_dir):
    """A row closed by the gate coming back on is NOT reopened by the next off
    period (that is a new period): one new, unsurfaced row pages once."""
    from genesis.db.crud import observations

    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    (first,) = await _rows(db, resolved=False)
    await _backdate(db, first["id"], days=1)  # paged

    cfg.write_text("manual_approval_required: true\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    (closed,) = await _rows(db, resolved=True)
    assert not closed["resolution_notes"].startswith("auto-expired")

    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    assert [r["id"] for r in await _rows(db, resolved=True)] == [first["id"]]
    (new,) = await _rows(db, resolved=False)
    assert new["id"] != first["id"]
    unsurfaced = await observations.get_unsurfaced(db, priority_filter=("critical",))
    assert [r["id"] for r in unsurfaced] == [new["id"]]


async def test_new_off_period_after_resolve_opens_exactly_one_new_row(db, policy_dir):
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    (first,) = await _rows(db, resolved=False)
    await _backdate(db, first["id"], days=1)

    cfg.write_text("manual_approval_required: true\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    cfg.write_text("manual_approval_required: false\n")
    for _ in range(3):
        await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    open_rows = await _rows(db, resolved=False)
    assert len(open_rows) == 1
    assert open_rows[0]["id"] != first["id"]
    assert open_rows[0]["surfaced_at"] is None  # the new period pages once
    assert len(await _rows(db)) == 2


async def _legacy_row(db, monkeypatch):
    """An open alert written by the pre-change writer: origin derived from an
    owner session's env, the type's TTL, already paged."""
    from genesis.db.crud import observations
    from genesis.memory.provenance import SESSION_ORIGIN_ENV

    monkeypatch.setenv(SESSION_ORIGIN_ENV, "owner")
    await observations.create(
        db,
        id="legacy",
        source=SOURCE,
        type=TYPE,
        content="Approval gate DISABLED via user via mcp settings_update (confirmed): ...",
        priority="critical",
        created_at="2026-12-20T00:00:00+00:00",
        content_hash=settings_mod._GATE_DISABLE_ALERT_HASH,
        skip_if_duplicate=True,
    )
    monkeypatch.delenv(SESSION_ORIGIN_ENV)
    await db.execute(
        "UPDATE observations SET surfaced_at = created_at WHERE id = 'legacy'",
    )
    await db.commit()
    (row,) = await _rows(db, resolved=False)
    assert row["origin_class"] == "owner"


async def test_legacy_open_row_is_kept_not_doubled_while_off(db, policy_dir, monkeypatch):
    await _legacy_row(db, monkeypatch)
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")

    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    assert [r["id"] for r in await _rows(db)] == ["legacy"]


async def test_legacy_open_row_is_resolved_on_gate_on(db, policy_dir, monkeypatch):
    await _legacy_row(db, monkeypatch)
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: true\n")

    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    assert await _rows(db, resolved=False) == []
    assert [r["id"] for r in await _rows(db, resolved=True)] == ["legacy"]


_REMEDIATION = "Settings → autonomous_cli_policy, manual_approval_required: true"


@pytest.mark.parametrize(
    "policy_source",
    ["config:autonomous_cli_policy.yaml", "env_defaults", "", "something-else"],
)
def test_reconcile_alert_text_fits_the_telegram_budget(policy_source):
    # The critical-observations job sends content[:200] to Telegram.
    text = settings_mod._gate_off_alert_text(
        settings_mod._gate_off_source_hint(policy_source),
    )
    assert len(text) <= 200
    assert _REMEDIATION in text[:200]


@pytest.mark.parametrize(
    "actor",
    ["user via mcp settings_update", "user via dashboard PUT", "x" * 500],
)
def test_writer_alert_text_fits_the_telegram_budget(actor):
    text = settings_mod._gate_off_alert_text(f"{actor} (confirmed)")
    assert len(text) <= 200
    assert _REMEDIATION in text[:200]


async def test_stored_alert_text_fits_the_telegram_budget(db, policy_dir):
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    (row,) = await _rows(db, resolved=False)
    assert len(row["content"]) <= 200
    assert _REMEDIATION in row["content"][:200]


# ── Tick wiring ──────────────────────────────────────────────────────────


async def test_check_wrapper_calls_reconcile(db, monkeypatch):
    calls = []

    async def _fake(conn, **_kw):
        calls.append(conn)

    monkeypatch.setattr(settings_mod, "reconcile_gate_disable_alert", _fake)
    await loop._check_approval_gate_disabled(db)
    assert calls == [db]


async def test_check_wrapper_swallows_exceptions(db, monkeypatch):
    async def _raise(*_a, **_kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(settings_mod, "reconcile_gate_disable_alert", _raise)
    await loop._check_approval_gate_disabled(db)  # must not raise


async def test_check_wrapper_noop_without_db(monkeypatch):
    # Asserted after the call: an assertion raised inside the wrapper would be
    # swallowed by its own exception guard, and the test could never fail.
    from unittest.mock import AsyncMock

    reconcile = AsyncMock()
    monkeypatch.setattr(settings_mod, "reconcile_gate_disable_alert", reconcile)
    await loop._check_approval_gate_disabled(None)
    reconcile.assert_not_awaited()


def _no_tracked_task(monkeypatch):
    def _fake_tracked_task(coro, *, name="", **kw):
        coro.close()
        return None

    monkeypatch.setattr("genesis.util.tasks.tracked_task", _fake_tracked_task)


@pytest.mark.usefixtures("quiet_live_tick")
async def test_on_tick_calls_the_gate_check(db, monkeypatch):
    _no_tracked_task(monkeypatch)
    calls = []

    async def _fake(conn, **_kw):
        calls.append(conn)

    monkeypatch.setattr(settings_mod, "reconcile_gate_disable_alert", _fake)
    aw = loop.AwarenessLoop(db=db, collectors=[])
    await aw._on_tick()

    assert calls == [db]


@pytest.mark.usefixtures("quiet_live_tick")
async def test_on_tick_survives_an_exception_in_the_gate_check(db, monkeypatch):
    _no_tracked_task(monkeypatch)
    after = []

    async def _raise(*_a, **_kw):
        raise RuntimeError("boom")

    async def _later_step(conn):
        after.append(conn)

    monkeypatch.setattr(settings_mod, "reconcile_gate_disable_alert", _raise)
    # A step wired after the gate check in the same tick: it still runs.
    monkeypatch.setattr(loop, "_persist_health_alerts", _later_step)
    aw = loop.AwarenessLoop(db=db, collectors=[])
    await aw._on_tick()

    assert after == [db]
    assert aw._tick_count == 1
