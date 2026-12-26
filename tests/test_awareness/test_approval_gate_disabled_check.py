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


async def test_a_malformed_policy_file_follows_what_the_gate_enforces(db, policy_dir, monkeypatch):
    """A malformed file is not a load failure: the real loader returns its env
    defaults, the gate enforces those, and the alert follows them."""
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    assert len(await _rows(db, resolved=False)) == 1

    cfg.write_text("manual_approval_required: [unclosed\n")
    assert cli_policy.load_autonomous_cli_policy(cfg).manual_approval_required is True
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    assert await _rows(db, resolved=False) == []

    monkeypatch.setenv(_ENV, "false")  # the env default itself is off
    assert cli_policy.load_autonomous_cli_policy(cfg).manual_approval_required is False
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    assert len(await _rows(db, resolved=False)) == 1


# ── One settings write interleaved with one tick, at every statement boundary ──
#
# The tick and the settings writers run in different processes and each helper
# commits after every statement, so what another process can do is land its own
# statements between two of ours. The sweep below does exactly that on one
# connection, for every boundary of every transition.

_LIVE = settings_mod._GATE_DISABLE_ALERT_HASH
_ENDED_ID = settings_mod._GATE_DISABLE_ALERT_ENDED_HASH


class _Policy:
    source = "env_defaults"

    def __init__(self, gate_on: bool):
        self.manual_approval_required = gate_on


class _Boundary:
    """A connection that lets one other writer in just before its *at*-th statement."""

    def __init__(self, db, at, elsewhere):
        self._db, self._at, self._elsewhere = db, at, elsewhere
        self.seen = 0
        self.fired = False

    async def execute(self, sql, params=()):
        if self.seen == self._at and not self.fired:
            self.fired = True
            await self._elsewhere()
        self.seen += 1
        return await self._db.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._db, name)


async def _seed(db, state):
    """One starting state for the gate-off alert's rows. Returns the id of a row
    left open under the ended identity, when the state has one."""
    from datetime import UTC, datetime

    from genesis.db.crud import observations

    await db.execute("DELETE FROM observations WHERE source = ?", (SOURCE,))
    await db.commit()
    if state == "nothing":
        return None
    await observations.create(
        db,
        id=f"seed-{state}",
        source=SOURCE,
        type=TYPE,
        content="seeded",
        priority="critical",
        created_at=datetime.now(UTC).isoformat(),
        content_hash=_ENDED_ID if state == "stranded" else _LIVE,
        origin_class="first_party",
    )
    if state in ("closed-surfaced", "ttl-closed"):
        await observations.mark_surfaced(db, [f"seed-{state}"], datetime.now(UTC).isoformat())
    if state != "open" and state != "stranded":
        notes = "auto-expired (TTL)" if state == "ttl-closed" else "seen"
        await db.execute(
            "UPDATE observations SET resolved = 1, resolved_at = ?, resolution_notes = ? "
            "WHERE id = ?",
            (datetime.now(UTC).isoformat(), notes, f"seed-{state}"),
        )
        await db.commit()
    return f"seed-{state}" if state == "stranded" else None


_STATES = ("nothing", "open", "closed-unsurfaced", "closed-surfaced", "ttl-closed", "stranded")
#: transition -> (how it is run, the gate state it believes in)
_TRANSITIONS = {
    "tick-sees-on": True,
    "tick-sees-off": False,
    "settings-re-enable": True,
    "settings-confirmed-disable": False,
}
#: the concurrent settings write -> the gate state it leaves
_ELSEWHERE = {"confirmed-disable": False, "re-enable": True}


async def test_no_interleaving_strands_reopens_or_doubles_the_alert(db, monkeypatch, tmp_path):
    """Issue #6026: after one settings write lands at any statement boundary of
    a tick or of another settings write, no open row sits under the ended
    identity, no ended row is reopened, and one condition has at most one open
    row. One more tick in the final gate state then leaves the rows matching
    the gate."""
    from contextlib import asynccontextmanager

    target = {"db": db}

    @asynccontextmanager
    async def _current(_path):
        yield target["db"]

    monkeypatch.setattr("genesis.db.connection.get_raw_db", _current)
    monkeypatch.setattr("genesis.env.genesis_db_path", lambda: tmp_path / "unused.db")

    async def _run(name, conn):
        if name.startswith("tick"):
            await settings_mod.reconcile_gate_disable_alert(
                conn, policy_loader=lambda: _Policy(_TRANSITIONS[name])
            )
            return
        target["db"] = conn
        try:
            if name == "settings-re-enable":
                await settings_mod.resolve_gate_disable_alert("a settings writer")
            else:
                await settings_mod.write_gate_disable_alert("a settings writer")
        finally:
            target["db"] = db

    async def _open_rows():
        rows = await _rows(db, resolved=False)
        return (
            [r["id"] for r in rows if r["content_hash"] == _LIVE],
            [r["id"] for r in rows if r["content_hash"] == _ENDED_ID],
        )

    broken: list[str] = []
    stale: set[tuple[str, str]] = set()
    cells = 0
    for state in _STATES:
        for transition in _TRANSITIONS:
            for elsewhere, leaves_gate_on in _ELSEWHERE.items():
                # A tick read the policy before its first statement, so the
                # write that lands inside it decides the final state. Two
                # settings writes that disagree can have saved in either order.
                if transition.startswith("tick"):
                    finals = (leaves_gate_on,)
                else:
                    finals = tuple(sorted({_TRANSITIONS[transition], leaves_gate_on}))
                at = 0
                while True:
                    for final_on in finals:
                        cells += 1
                        cell = f"{state} | {transition} | {elsewhere} at {at} | gate ends {'on' if final_on else 'off'}"
                        stranded = await _seed(db, state)

                        async def _other(name=elsewhere):
                            other = (
                                "settings-re-enable"
                                if name == "re-enable"
                                else "settings-confirmed-disable"
                            )
                            await _run(other, db)

                        boundary = _Boundary(db, at, _other)
                        await _run(transition, boundary)
                        landed_inside = boundary.fired
                        assert landed_inside or at, f"{transition} issued no statement"
                        if not landed_inside:
                            await _other()  # after the transition's last statement

                        an_end_ran = _TRANSITIONS[transition] or leaves_gate_on
                        live, ended = await _open_rows()
                        allowed = set() if an_end_ran or not stranded else {stranded}
                        if set(ended) - allowed:
                            broken.append(f"open under the ended identity: {cell}: {ended}")
                        if len(live) > 1:
                            broken.append(f"two open rows for one condition: {cell}: {live}")
                        if live and final_on:
                            stale.add((transition, elsewhere))

                        await settings_mod.reconcile_gate_disable_alert(
                            db, policy_loader=lambda on=final_on: _Policy(on)
                        )
                        live, ended = await _open_rows()
                        if final_on and (live or ended):
                            broken.append(f"open after a gate-on tick: {cell}: {live + ended}")
                        if not final_on and (len(live) > 1 or set(ended) - allowed):
                            broken.append(f"wrong after a gate-off tick: {cell}: {live} {ended}")
                    if not landed_inside:
                        break
                    at += 1
                    assert at < 40, f"{transition} never finished issuing statements"

    assert not broken, f"{len(broken)} of {cells} cells:\n" + "\n".join(broken)
    # Not fixed here, and named so it is not mistaken for coverage: a writer
    # that decided on a gate state the other write then changed still opens its
    # row, which stays until the next tick. Only these pairs may do that.
    assert ("tick-sees-off", "re-enable") in stale
    assert stale <= {
        ("tick-sees-off", "re-enable"),
        ("settings-confirmed-disable", "re-enable"),
        ("settings-re-enable", "confirmed-disable"),
    }, stale


async def test_a_disable_confirmed_inside_a_re_enable_keeps_its_alert_open(
    db, monkeypatch, tmp_path
):
    """The re-enable path is two statements: the period end, then a close of
    any other open row of the source. A confirmed disable that lands between
    them belongs to the next off period, so the second statement must leave it
    open: closed there, it would page a tick late at best."""
    from contextlib import asynccontextmanager

    target = {"db": db}

    @asynccontextmanager
    async def _current(_path):
        yield target["db"]

    monkeypatch.setattr("genesis.db.connection.get_raw_db", _current)
    monkeypatch.setattr("genesis.env.genesis_db_path", lambda: tmp_path / "unused.db")

    async def _confirmed_disable():
        target["db"] = db
        await settings_mod.write_gate_disable_alert("another settings writer")

    boundary = _Boundary(db, 1, _confirmed_disable)
    target["db"] = boundary
    await settings_mod.resolve_gate_disable_alert("a settings writer")
    assert boundary.fired and boundary.seen >= 2, "the re-enable issued fewer than two statements"

    (row,) = await _rows(db, resolved=False)
    assert row["content_hash"] == _LIVE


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


_ENDED = settings_mod._GATE_DISABLE_ALERT_ENDED_HASH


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


async def _unsurfaced_ids(db):
    from genesis.db.crud import observations

    return [r["id"] for r in await observations.get_unsurfaced(db, priority_filter=("critical",))]


async def test_gate_off_pages_once_and_repeated_ticks_page_nothing_new(db, policy_dir):
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    (first,) = await _rows(db, resolved=False)
    assert await _unsurfaced_ids(db) == [first["id"]]  # one page owed
    await _backdate(db, first["id"], days=1)  # paged

    for _ in range(3):
        await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    assert [r["id"] for r in await _rows(db)] == [first["id"]]
    assert await _unsurfaced_ids(db) == []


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
    assert await _unsurfaced_ids(db) == []


async def test_outage_longer_than_the_ttl_reopens_the_same_paged_row(db, policy_dir):
    """The server was down past the 3-day TTL while the gate stayed off: the
    boot-time migration sweep closes the open row before any tick runs. The
    first tick reopens that already-paged row instead of paging a new one."""
    from datetime import UTC, datetime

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
    assert await _unsurfaced_ids(db) == []


async def test_gate_fixed_during_an_outage_then_off_again_pages_one_new_row(db, policy_dir):
    """The gate was turned back on while the server was down past the TTL: the
    boot sweep closed the row as auto-expired and no tick saw the gate off
    again before it came back on. The gate-on tick moves that period's rows to
    the ended identity, so a later off period opens and pages a new row
    instead of reopening the old, already-paged one."""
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
    assert ended["content_hash"] == _ENDED

    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    (new,) = await _rows(db, resolved=False)
    assert new["id"] != first["id"]
    assert await _unsurfaced_ids(db) == [new["id"]]


async def test_mcp_reenable_after_a_ttl_close_ends_that_off_period(
    tmp_path, policy_dir, monkeypatch
):
    """The settings tool re-enables the gate when the TTL already closed the
    row (no tick saw the gate on): the writer moves that off period's rows to
    the ended identity, so a later off period pages a new row instead of
    reopening the old one."""
    import aiosqlite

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
        assert ended["content_hash"] == _ENDED
        await settings_mod.reconcile_gate_disable_alert(conn, policy_loader=_loader(cfg))
        (new,) = await _rows(conn, resolved=False)
        assert new["id"] != first["id"]
        assert await _unsurfaced_ids(conn) == [new["id"]]


# ── Any close after the page silences the off period until the gate is seen on ─


async def _page_then_close(db, cfg, notes="seen"):
    """Gate off -> one paged row -> something resolves it (the owner's
    dashboard resolve or any other writer; *notes* as it wrote them).
    Returns the closed row's id."""
    from genesis.db.crud import observations

    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    (first,) = await _rows(db, resolved=False)
    await _backdate(db, first["id"], days=1)  # paged
    assert await observations.resolve(
        db, first["id"], resolved_at="2026-12-23T00:00:00+00:00", resolution_notes=notes
    )
    return first["id"]


async def _assert_quiet(db, closed_id):
    assert await _rows(db, resolved=False) == []
    assert [r["id"] for r in await _rows(db)] == [closed_id]
    assert await _unsurfaced_ids(db) == []


@pytest.mark.parametrize("notes", ["seen", "merged", ""])
async def test_any_close_after_the_page_keeps_the_off_period_quiet(db, policy_dir, notes):
    """The owner's dismiss ("seen"), a reflection dedup ("merged"), a session's
    observation_resolve: whoever closes the paged row, later ticks create,
    reopen and page nothing while the gate stays off (owner ruling)."""
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    closed = await _page_then_close(db, cfg, notes)

    for _ in range(3):
        await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    await _assert_quiet(db, closed)
    (row,) = await _rows(db)
    assert row["resolution_notes"] == notes  # kept, not reopened


async def test_an_alert_resolved_before_it_paged_still_pages(db, policy_dir):
    """A row closed before the pager ever saw it does not silence the period:
    the next tick reopens it, still unsurfaced, so it pages."""
    from genesis.db.crud import observations

    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    (first,) = await _rows(db, resolved=False)
    assert await observations.resolve(
        db, first["id"], resolved_at="2026-12-23T00:00:00+00:00", resolution_notes="seen"
    )

    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    assert [r["id"] for r in await _rows(db, resolved=False)] == [first["id"]]
    assert await _unsurfaced_ids(db) == [first["id"]]


async def test_a_closed_alert_stays_quiet_until_the_gate_is_seen_on(db, policy_dir):
    """Closed after the page while the gate stays off: quiet. Once a tick sees
    the gate on, the period's rows move to the ended identity and the next off
    period pages exactly one new row."""
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    closed = await _page_then_close(db, cfg)
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    await _assert_quiet(db, closed)

    cfg.write_text("manual_approval_required: true\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    (ended,) = await _rows(db, resolved=True)
    assert ended["content_hash"] == _ENDED

    cfg.write_text("manual_approval_required: false\n")
    for _ in range(2):
        await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    (new,) = await _rows(db, resolved=False)
    assert new["id"] != closed
    assert new["content_hash"] == settings_mod._GATE_DISABLE_ALERT_HASH
    assert len(await _rows(db)) == 2
    assert await _unsurfaced_ids(db) == [new["id"]]


async def test_a_close_ended_by_a_settings_reenable_lets_the_next_off_period_page(
    tmp_path, policy_dir, monkeypatch
):
    """Closed after the page while off, then the settings tool re-enables the
    gate (no tick saw it on): the writer ends that off period, so the next one
    pages one new row."""
    import aiosqlite

    from genesis.db.schema import create_all_tables

    db_path = tmp_path / "genesis.db"
    monkeypatch.setattr("genesis.env.genesis_db_path", lambda: db_path)
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"

    async with aiosqlite.connect(db_path) as conn:
        conn.row_factory = aiosqlite.Row
        await create_all_tables(conn)
        await conn.commit()
        closed = await _page_then_close(conn, cfg)
        await settings_mod.reconcile_gate_disable_alert(conn, policy_loader=_loader(cfg))
        await _assert_quiet(conn, closed)

    await settings_mod.resolve_gate_disable_alert("test settings_update")

    async with aiosqlite.connect(db_path) as conn:
        conn.row_factory = aiosqlite.Row
        (ended,) = await _rows(conn, resolved=True)
        assert ended["content_hash"] == _ENDED
        await settings_mod.reconcile_gate_disable_alert(conn, policy_loader=_loader(cfg))
        (new,) = await _rows(conn, resolved=False)
        assert new["id"] != closed
        assert await _unsurfaced_ids(conn) == [new["id"]]


async def test_gate_on_then_off_again_after_a_paged_period_pages_one_new_row(db, policy_dir):
    """A row closed by the gate coming back on is NOT reopened by the next off
    period (that is a new period): one new, unsurfaced row pages once."""
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    (first,) = await _rows(db, resolved=False)
    await _backdate(db, first["id"], days=1)  # paged

    cfg.write_text("manual_approval_required: true\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))
    (closed,) = await _rows(db, resolved=True)
    assert closed["content_hash"] == _ENDED

    cfg.write_text("manual_approval_required: false\n")
    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    assert [r["id"] for r in await _rows(db, resolved=True)] == [first["id"]]
    (new,) = await _rows(db, resolved=False)
    assert new["id"] != first["id"]
    assert await _unsurfaced_ids(db) == [new["id"]]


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


@pytest.mark.parametrize("content", ["approval_gate_disabled_alert", "alert:approval-gate-off"])
async def test_a_forged_low_priority_row_cannot_keep_the_alert_from_paging(db, policy_dir, content):
    """A session's observation_write hashes its content: it cannot produce the
    alert's identity, and a low-priority row with the legacy hash is not kept
    as the alert, so the real critical alert still opens and pages."""
    import hashlib

    from genesis.db.crud import observations

    await observations.create(
        db,
        id="forged",
        source=SOURCE,
        type=TYPE,
        content=content,
        priority="low",
        created_at="2026-12-22T00:00:00+00:00",
        content_hash=hashlib.sha256(content.encode()).hexdigest(),
        skip_if_duplicate=True,
        origin_class="first_party",
    )
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")

    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    hashes = [
        (await observations.get_by_id(db, i))["content_hash"] for i in await _unsurfaced_ids(db)
    ]
    assert hashes == [settings_mod._GATE_DISABLE_ALERT_HASH]


# ── Rows the pre-change writer left under the legacy identity ────────────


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
        content_hash=settings_mod._GATE_DISABLE_ALERT_LEGACY_HASH,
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

    for _ in range(2):
        await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    (row,) = await _rows(db)
    assert row["id"] == "legacy" and row["resolved"] == 0
    assert row["content_hash"] == settings_mod._GATE_DISABLE_ALERT_HASH
    assert await _unsurfaced_ids(db) == []  # already paged: no second page


@pytest.mark.parametrize("closing", ["seen", "auto-expired (TTL)"])
async def test_a_closed_legacy_row_does_not_silence_the_off_period(
    db, policy_dir, monkeypatch, closing
):
    """A legacy row someone dismissed, or the TTL closed, may belong to an off
    period that ended long ago. It stays under the legacy identity, so it
    neither silences nor resumes anything: the current off period opens one
    new row, which pages."""
    await _legacy_row(db, monkeypatch)
    await db.execute(
        "UPDATE observations SET resolved = 1, resolved_at = created_at, resolution_notes = ? WHERE id = 'legacy'",
        (closing,),
    )
    await db.commit()
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: false\n")

    for _ in range(2):
        await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    (legacy,) = await _rows(db, resolved=True)
    assert legacy["id"] == "legacy"
    assert legacy["content_hash"] == settings_mod._GATE_DISABLE_ALERT_LEGACY_HASH
    assert legacy["resolution_notes"] == closing
    (new,) = await _rows(db, resolved=False)
    assert new["content_hash"] == settings_mod._GATE_DISABLE_ALERT_HASH
    assert await _unsurfaced_ids(db) == [new["id"]]


async def test_legacy_open_row_is_resolved_on_gate_on(db, policy_dir, monkeypatch):
    await _legacy_row(db, monkeypatch)
    tmp, _ = policy_dir
    cfg = tmp / "autonomous_cli_policy.yaml"
    cfg.write_text("manual_approval_required: true\n")

    await settings_mod.reconcile_gate_disable_alert(db, policy_loader=_loader(cfg))

    assert await _rows(db, resolved=False) == []
    (row,) = await _rows(db, resolved=True)
    assert row["id"] == "legacy" and row["content_hash"] == _ENDED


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
