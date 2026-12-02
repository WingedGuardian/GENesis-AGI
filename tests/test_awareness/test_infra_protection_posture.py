"""Silent-skip closure Phase 3 — infra protection posture alarm.

#1082 provisions systemd-oomd and #1083 reconciles the container swap knob,
but a STABLE unprotected box still produced no signal anywhere (infra_profile
only fires infrastructure_drift on a fact-hash CHANGE — observed live: a
sibling install ran for weeks with swap disabled and no systemd-oomd until a
memory spike wedged it). The posture check un-blinds that: missing memory-plane
protections raise one non-paging 'high' infrastructure_alert that supersedes on
posture change and auto-resolves on recovery; a stale profile (>3d) raises a
distinct posture-UNKNOWN alert instead of asserting from dead facts.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta

import aiosqlite
import pytest

from genesis.awareness import loop as _loop
from genesis.awareness.loop import (
    _check_infra_protection_posture,
    _infra_missing_protections,
    _resolve_infra_protection_posture,
)
from genesis.db.schema._tables import TABLES

SOURCE = "infra_protection_posture_monitor"


async def _setup() -> aiosqlite.Connection:
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await db.execute(TABLES["observations"])
    await db.commit()
    return db


async def _alerts(db) -> list[dict]:
    async with db.execute(
        "SELECT id, priority, resolved, content, content_hash, resolution_notes "
        "FROM observations WHERE source = ? AND type = 'infrastructure_alert'",
        (SOURCE,),
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


def _open(alerts: list[dict]) -> list[dict]:
    return [a for a in alerts if a["resolved"] == 0]


def _profile(
    *,
    swap_max: object = "max",
    oomd: object = True,
    oomd_um: object = None,
    oomd_active: object = True,
    tasksmax_ok: object = True,
    oom_adj_ok: object = True,
    host_swap_kb: object = 8_000_000,
    knob: object = "true",
    networkd_route: object = True,
    keepconfig: object = True,
    watchdog: object = True,
    tailscaled: object = None,
    ts_watchdog: object = None,
    cc_tmp_isolated: object = True,
    falkordb_active: object = None,
    falkordb_socket: object = False,
    falkordb_enabled: object = None,
    falkordb_mode: object = None,
    container: object = "lxc",
    age_days: float = 0.0,
    collected_at: object = "auto",
) -> dict:
    """Fabricate a profile in the real on-disk shape (sections.<plane>.facts)."""
    if collected_at == "auto":
        collected_at = (datetime.now(UTC) - timedelta(days=age_days)).isoformat()
    profile: dict = {
        "sections": {
            "memory": {
                "status": "ok",
                "facts": {
                    "cgroup_memory_swap_max": swap_max,
                    "oomd_user_slice_kill": oomd,
                    "oomd_user_manager_monitored": oomd_um,
                    "oomd_active": oomd_active,
                    "pid_ceiling_effective_ok": tasksmax_ok,
                    "oom_score_adj_declared_ok": oom_adj_ok,
                    # meminfo swap is NOT virtualized: 0 here on a HEALTHY
                    # container (verified live 2026-07-16) — the check must
                    # never key on it.
                    "swap_total": 0,
                },
            },
            "host_system": {"status": "ok", "facts": {"swap_total_kb": host_swap_kb}},
            "host_virt": {
                "status": "ok",
                "facts": {"container_limits": {"limits.memory.swap": knob}},
            },
            "network": {
                "status": "ok",
                "facts": {
                    "networkd_manages_default_route": networkd_route,
                    "networkd_default_route_keepconfig": keepconfig,
                    "network_watchdog_enabled": watchdog,
                    "tailscaled_loaded": tailscaled,
                    "tailscale_watchdog_unit_state": ts_watchdog,
                },
            },
            "virt": {"status": "ok", "facts": {"container": container}},
            "storage": {"status": "ok", "facts": {"cc_tmp_isolated": cc_tmp_isolated}},
            # Graph engine. Defaults are the unprovisioned state (no unit, no
            # socket), which must stay SILENT — the engine is opt-in and most
            # installs will never arm it.
            "falkordb": {
                "status": "ok",
                # Volatile states live in METRICS (infra_profile/types.py):
                # facts are hashed, and hashing a value that flips on every
                # engine restart bills an LLM annotation each time.
                "facts": {
                    "unit": "genesis-falkordb.service",
                    "unit_enabled": falkordb_enabled,
                    # The graphstore lever as the collector read it: the
                    # dependency signal, independent of unit enablement.
                    "graphstore_mode": falkordb_mode,
                },
                "metrics": {
                    "unit_active_state": falkordb_active,
                    "socket_present": falkordb_socket,
                },
            },
        }
    }
    if collected_at is not None:
        profile["collected_at"] = collected_at
    return profile


def _use_profile(monkeypatch, profile: dict) -> None:
    monkeypatch.setattr(_loop, "load_profile", lambda: profile)


@pytest.fixture(autouse=True)
def _reset_cooldown():
    _loop._last_infra_posture_alert_at = 0.0
    _loop._last_infra_posture_key = ""
    yield
    _loop._last_infra_posture_alert_at = 0.0
    _loop._last_infra_posture_key = ""


# ── rule semantics ──────────────────────────────────────────────────────────


_ALL_DEFECTS = dict(
    swap_max=0,
    oomd=False,
    oomd_um=False,
    tasksmax_ok=False,
    oom_adj_ok=False,
    host_swap_kb=0,
    knob="false",
    networkd_route=True,  # networkd owns the route, so the network rules apply
    keepconfig=False,
    watchdog=False,
    tailscaled=True,  # tailscaled installed, its watchdog timer not
    ts_watchdog="",
    cc_tmp_isolated=False,
    falkordb_active="active",  # armed...
    falkordb_socket=False,     # ...but its socket never appeared
)


def test_all_defects_detected():
    assert _infra_missing_protections(_profile(**_ALL_DEFECTS)) == [
        "cc_tmp_shared_fs",
        "container_swap_disabled",
        "container_swap_knob_off",
        "falkordb_socket_missing",
        "host_swap_absent",
        "network_watchdog_absent",
        "networkd_keepconfig_missing",
        "oom_adj_declaration_not_applied",
        "oomd_pressure_kill_off",
        "oomd_user_manager_unmonitored",
        "pid_ceiling_unprovisioned",
        "tailscale_watchdog_absent",
    ]


def test_pid_ceiling_unprovisioned_only_on_explicit_false():
    # Explicit False (effective ceiling still on systemd's 33% default) → defect.
    assert "pid_ceiling_unprovisioned" in _infra_missing_protections(_profile(tasksmax_ok=False))
    # Raised (True) → silent.
    assert "pid_ceiling_unprovisioned" not in _infra_missing_protections(_profile(tasksmax_ok=True))
    # Absent / unreadable (None) → silent (explicit-value discipline).
    assert "pid_ceiling_unprovisioned" not in _infra_missing_protections(_profile(tasksmax_ok=None))


def test_healthy_profile_no_defects():
    assert _infra_missing_protections(_profile()) == []


@pytest.mark.parametrize(
    "knob",
    ["false", "0", "no", "off", "FALSE", "Off", " no ", "0B"],
)
def test_incus_false_swap_words_are_detected(knob):
    assert "container_swap_knob_off" in _infra_missing_protections(_profile(knob=knob))


@pytest.mark.parametrize(
    "knob",
    ["true", "1", "yes", "on", "4294967296", "4GiB", "", None],
)
def test_swap_on_and_unset_values_are_healthy(knob):
    assert "container_swap_knob_off" not in _infra_missing_protections(_profile(knob=knob))


def test_absent_swap_knob_is_healthy():
    profile = _profile()
    del profile["sections"]["host_virt"]["facts"]["container_limits"]["limits.memory.swap"]
    assert "container_swap_knob_off" not in _infra_missing_protections(profile)


def test_cc_tmp_shared_fs_detected_in_lxc():
    # cc-tmp NOT isolated on an lxc container → the nag fires.
    assert "cc_tmp_shared_fs" in _infra_missing_protections(
        _profile(cc_tmp_isolated=False, container="lxc")
    )


def test_cc_tmp_isolated_is_silent():
    # cc-tmp on its own volume → no nag.
    assert "cc_tmp_shared_fs" not in _infra_missing_protections(_profile(cc_tmp_isolated=True))


def test_cc_tmp_not_nagged_off_lxc():
    # Non-container topology: the remedy (a dedicated incus volume) is not
    # actionable, so a False fact must stay silent.
    assert "cc_tmp_shared_fs" not in _infra_missing_protections(
        _profile(cc_tmp_isolated=False, container="none")
    )


def test_cc_tmp_fact_absent_is_silent():
    # Fact not yet collected (pre-bootstrap) → silent.
    prof = _profile(container="lxc")
    del prof["sections"]["storage"]["facts"]["cc_tmp_isolated"]
    assert "cc_tmp_shared_fs" not in _infra_missing_protections(prof)


def test_absent_facts_are_silent():
    # No guardian host plane, no host_virt, empty memory facts — a public
    # install missing optional planes must never false-alarm.
    assert _infra_missing_protections({"sections": {"memory": {"status": "ok", "facts": {}}}}) == []
    assert _infra_missing_protections({}) == []


def test_not_ok_section_facts_are_ignored():
    # Codex P2 (PR #1096): a per-section collector failure RETAINS the
    # previous facts (status=error/unavailable) while the top-level
    # collected_at still bumps — rules must never assert from those.
    profile = _profile(swap_max=0, oomd=False, host_swap_kb=0, knob="false")
    for plane in ("memory", "host_system", "host_virt"):
        profile["sections"][plane]["status"] = "error"
    assert _infra_missing_protections(profile) == []


def test_cgroup_v1_gates_oomd_rule():
    # swap knob unreadable (None = cgroup v1) → oomd pressure-kill cannot work
    # there, so oomd=False must not alert.
    assert _infra_missing_protections(_profile(swap_max=None, oomd=False)) == []


def test_bool_false_is_not_explicit_zero():
    # bool is an int subclass (False == 0); a malformed bool fact must not
    # read as "explicitly zero".
    assert "container_swap_disabled" not in _infra_missing_protections(_profile(swap_max=False))
    assert "host_swap_absent" not in _infra_missing_protections(_profile(host_swap_kb=False))


def test_nonzero_swap_limit_is_healthy():
    # A numeric limit is a SET limit, not the wedge state.
    assert _infra_missing_protections(_profile(swap_max=1_073_741_824)) == []


def test_absent_knob_is_healthy():
    # incus default is true — only an explicit "false" alerts.
    profile = _profile()
    del profile["sections"]["host_virt"]["facts"]["container_limits"]
    assert _infra_missing_protections(profile) == []


# ── network-plane rules (gated on networkd managing the default route) ───────


def test_network_defects_when_networkd_manages():
    # networkd owns the default route but neither protection is installed.
    missing = _infra_missing_protections(
        _profile(networkd_route=True, keepconfig=False, watchdog=False)
    )
    assert missing == ["network_watchdog_absent", "networkd_keepconfig_missing"]


def test_networkmanager_box_suppressed():
    # networkd does NOT manage the route (NetworkManager / foreign) — the
    # protections are not applicable, so False facts must stay silent. This is
    # the whole point of the disambiguation gate (no false-positive on a public
    # NetworkManager install).
    assert (
        _infra_missing_protections(_profile(networkd_route=False, keepconfig=False, watchdog=False))
        == []
    )


def test_networkd_gate_absent_suppressed():
    # An OLD profile collected before this fact existed: the network section is
    # ok but has no networkd_manages_default_route key → suppressed until the
    # next collection re-populates it (never assert from a missing gate).
    profile = _profile(keepconfig=False, watchdog=False)
    del profile["sections"]["network"]["facts"]["networkd_manages_default_route"]
    assert _infra_missing_protections(profile) == []


def test_network_gate_requires_bool_true():
    # Strict `is True` (mirrors the explicit-value discipline): a stringy
    # "true" is not the bool the collector emits, so it must not enable the
    # rules — a malformed fact fails safe (suppress), never false-alarms.
    assert (
        _infra_missing_protections(
            _profile(networkd_route="true", keepconfig=False, watchdog=False)
        )
        == []
    )


def test_network_protections_present_are_silent():
    assert _infra_missing_protections(_profile(networkd_route=True)) == []


def test_network_not_ok_section_is_ignored():
    # Codex P2 parity: a failing network collector RETAINS facts with
    # status=error — the rules must not assert from them.
    profile = _profile(networkd_route=True, keepconfig=False, watchdog=False)
    profile["sections"]["network"]["status"] = "error"
    assert _infra_missing_protections(profile) == []


# ── alert lifecycle ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unprotected_profile_raises_high_alert(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _profile(swap_max=0, oomd=False))
        await _check_infra_protection_posture(db)
        alerts = await _alerts(db)
        assert len(alerts) == 1
        assert alerts[0]["priority"] == "high"  # non-paging by design
        assert alerts[0]["resolved"] == 0
        assert "container_swap_disabled" in alerts[0]["content"]
        assert "oomd_pressure_kill_off" in alerts[0]["content"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_healthy_profile_is_silent(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _profile())
        await _check_infra_protection_posture(db)
        assert await _alerts(db) == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_empty_profile_is_silent(monkeypatch):
    # Pre-first-refresh (fresh install): load_profile() returns {}.
    db = await _setup()
    try:
        _use_profile(monkeypatch, {})
        await _check_infra_protection_posture(db)
        assert await _alerts(db) == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_missing_collected_at_is_silent(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _profile(swap_max=0, collected_at=None))
        await _check_infra_protection_posture(db)
        assert await _alerts(db) == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_stable_state_keeps_one_open_row(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _profile(swap_max=0))
        await _check_infra_protection_posture(db)
        # Same state within the cooldown → early return.
        await _check_infra_protection_posture(db)
        # Same state past the cooldown (simulated by reset) → atomic dedup
        # (source + content_hash + resolved=0) still keeps one row.
        _loop._last_infra_posture_alert_at = 0.0
        await _check_infra_protection_posture(db)
        assert len(_open(await _alerts(db))) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_posture_change_supersedes_old_row(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _profile(swap_max=0, oomd=False))
        await _check_infra_protection_posture(db)
        # oomd healed, swap still bad — a NEW key bypasses the cooldown and
        # supersedes the old row: exactly one open row = the current state.
        _use_profile(monkeypatch, _profile(swap_max=0))
        await _check_infra_protection_posture(db)

        alerts = await _alerts(db)
        assert len(alerts) == 2
        open_rows = _open(alerts)
        assert len(open_rows) == 1
        assert "oomd_pressure_kill_off" not in open_rows[0]["content"]
        superseded = [a for a in alerts if a["resolved"] == 1]
        assert superseded[0]["resolution_notes"] == _loop._INFRA_POSTURE_SUPERSEDED_NOTE
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_recovery_resolves_alert(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _profile(swap_max=0))
        await _check_infra_protection_posture(db)
        assert len(_open(await _alerts(db))) == 1

        _use_profile(monkeypatch, _profile())
        await _check_infra_protection_posture(db)
        alerts = await _alerts(db)
        assert all(a["resolved"] == 1 for a in alerts)
        # Cooldown cleared → a re-degradation re-alerts promptly.
        assert _loop._last_infra_posture_alert_at == 0.0
        _use_profile(monkeypatch, _profile(swap_max=0))
        await _check_infra_protection_posture(db)
        assert len(_open(await _alerts(db))) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_stale_profile_alerts_unknown_not_posture(monkeypatch):
    db = await _setup()
    try:
        # Defect facts present, but the profile is 10 days old — the refresh
        # pipeline is broken; posture must NOT be asserted from dead facts.
        _use_profile(monkeypatch, _profile(swap_max=0, age_days=10))
        await _check_infra_protection_posture(db)
        alerts = await _alerts(db)
        assert len(alerts) == 1
        assert "UNKNOWN" in alerts[0]["content"]
        assert "container_swap_disabled" not in alerts[0]["content"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_fresh_profile_supersedes_stale_alert(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _profile(age_days=10))
        await _check_infra_protection_posture(db)
        assert len(_open(await _alerts(db))) == 1

        # A fresh, healthy profile lands → the stale-UNKNOWN row resolves.
        _use_profile(monkeypatch, _profile())
        await _check_infra_protection_posture(db)
        assert _open(await _alerts(db)) == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_none_db_and_resolve_are_noops():
    await _check_infra_protection_posture(None)  # must not raise
    await _resolve_infra_protection_posture(None)  # must not raise


@pytest.mark.asyncio
async def test_load_profile_error_never_raises(monkeypatch):
    db = await _setup()
    try:

        def _boom():
            raise OSError("disk gone")

        monkeypatch.setattr(_loop, "load_profile", _boom)
        await _check_infra_protection_posture(db)  # must not raise into the tick
        assert await _alerts(db) == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_unverifiable_plane_holds_resolve(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _profile(swap_max=0))
        await _check_infra_protection_posture(db)
        assert len(_open(await _alerts(db))) == 1

        # The memory collector starts failing: facts retained, status=error.
        # We can neither verify the defect nor the recovery — the alert must
        # HOLD (no false all-clear from stale facts), not resolve.
        broken = _profile(swap_max=0)
        broken["sections"]["memory"]["status"] = "error"
        _use_profile(monkeypatch, broken)
        await _check_infra_protection_posture(db)
        assert len(_open(await _alerts(db))) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_unavailable_empty_section_does_not_block_resolve(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _profile(swap_max=0))
        await _check_infra_protection_posture(db)
        assert len(_open(await _alerts(db))) == 1

        # Guardian-less install: host planes permanently "unavailable" with
        # EMPTY facts. They never contributed a rule and must not hold a
        # container-plane recovery hostage.
        healed = _profile()
        for plane in ("host_system", "host_virt"):
            healed["sections"][plane]["status"] = "unavailable"
            healed["sections"][plane]["facts"] = {}
        _use_profile(monkeypatch, healed)
        await _check_infra_protection_posture(db)
        assert _open(await _alerts(db)) == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_unarmed_engine_collector_failure_does_not_block_resolve(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _profile(swap_max=0))
        await _check_infra_protection_posture(db)
        assert len(_open(await _alerts(db))) == 1

        # The memory defect is fixed while the falkordb collector errors on an
        # install that never armed the engine: its retained facts are non-empty
        # (unit name, socket path) but fed no rule, so recovery must land.
        healed = _profile(falkordb_active="inactive", falkordb_enabled="disabled")
        healed["sections"]["falkordb"]["status"] = "error"
        _use_profile(monkeypatch, healed)
        await _check_infra_protection_posture(db)
        assert _open(await _alerts(db)) == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_alert_notes_unverifiable_planes(monkeypatch):
    db = await _setup()
    try:
        # A real defect in an ok section still alerts even while another
        # plane is unverifiable — and the content names the failing plane.
        profile = _profile(swap_max=0)
        profile["sections"]["host_system"]["status"] = "error"
        _use_profile(monkeypatch, profile)
        await _check_infra_protection_posture(db)
        open_rows = _open(await _alerts(db))
        assert len(open_rows) == 1
        assert "host_system" in open_rows[0]["content"]
    finally:
        await db.close()


def test_falkordb_unarmed_is_silent():
    """Unselected and unarmed: absent/disabled/stopped must never alert.

    Until the graphstore lever selects it, reads use NetworkX and nothing
    depends on the engine, so a rule that fired on "not running" would cry
    wolf on every box — the fastest way to get a posture check ignored.
    """
    for state in (None, "inactive", "failed", "activating"):
        found = _infra_missing_protections(_profile(falkordb_active=state))
        assert not [slug for slug in found if slug.startswith("falkordb")], state


def test_falkordb_active_with_socket_is_silent():
    found = _infra_missing_protections(
        _profile(falkordb_active="active", falkordb_socket=True)
    )
    assert "falkordb_socket_missing" not in found


def test_falkordb_active_without_socket_alerts():
    """systemd says healthy, every reader would fail to connect — the one
    combination worth waking someone for."""
    found = _infra_missing_protections(
        _profile(falkordb_active="active", falkordb_socket=False)
    )
    assert "falkordb_socket_missing" in found


def test_falkordb_stale_section_does_not_assert_posture():
    """A not-ok section retains previous readings; rules must not read them."""
    prof = _profile(falkordb_active="active", falkordb_socket=False)
    prof["sections"]["falkordb"]["status"] = "error"
    assert "falkordb_socket_missing" not in _infra_missing_protections(prof)


def test_falkordb_stale_section_holds_the_all_clear():
    """Going quiet is not the same as being fine.

    The rule's only inputs come from this section, so a collector failure makes
    it fall silent. Without falkordb in _POSTURE_PLANES that silence would read
    as recovery and RESOLVE an open alert while the engine is still broken and
    unobservable — the exact false all-clear the mechanism exists to prevent.
    """
    prof = _profile(falkordb_active="active", falkordb_socket=False)
    prof["sections"]["falkordb"]["status"] = "error"
    assert "falkordb" in _loop._infra_unverifiable_planes(prof)


def test_falkordb_armed_and_failed_alerts():
    """Type=notify never reports `active` for an engine that cannot load its
    module or never signals readiness: the unit cycles through the start
    limiter into `failed`. Armed (enabled), that is the failure to surface."""
    for enabled in ("enabled", "enabled-runtime"):
        found = _infra_missing_protections(
            _profile(falkordb_active="failed", falkordb_enabled=enabled)
        )
        assert "falkordb_unit_failed" in found, enabled


def test_falkordb_failed_but_never_armed_is_silent():
    for enabled in (None, "disabled", "static", "masked"):
        found = _infra_missing_protections(
            _profile(falkordb_active="failed", falkordb_enabled=enabled)
        )
        assert "falkordb_unit_failed" not in found, enabled


def test_an_unarmed_engine_never_holds_the_all_clear():
    """The collector always records the unit name and socket path, so retained
    facts are non-empty on every install. An engine that was never armed fed
    no rule, and its collector failing must not stall unrelated recovery."""
    prof = _profile(falkordb_active="inactive", falkordb_enabled="disabled")
    prof["sections"]["falkordb"]["status"] = "error"
    assert "falkordb" not in _loop._infra_unverifiable_planes(prof)


def test_an_armed_engine_still_holds_the_all_clear():
    prof = _profile(falkordb_active="failed", falkordb_enabled="enabled")
    prof["sections"]["falkordb"]["status"] = "error"
    assert "falkordb" in _loop._infra_unverifiable_planes(prof)


# ── armed by the graphstore lever, not only by enablement ──────────────────
#
# The repo's own guidance is START-only (`systemctl --user start
# genesis-falkordb`, in config/graphstore.yaml and the settings tool), so an
# engine reads depend on can be disabled at the unit level. Selecting
# `mode: falkordb` is what makes reads depend on it; that is the arming signal.


def test_a_selected_engine_that_failed_alerts_without_being_enabled():
    """Started, never enabled, then failed: reads are falling back, so alert."""
    for enabled in (None, "disabled", "static"):
        found = _infra_missing_protections(
            _profile(
                falkordb_active="failed",
                falkordb_enabled=enabled,
                falkordb_mode="falkordb",
            )
        )
        assert "falkordb_unit_failed" in found, enabled


def test_a_selected_engine_that_is_stopped_alerts():
    """A start-only unit after a reboot is `inactive`, never `failed`, and every
    recall still degrades to NetworkX with a warning. Enablement cannot see it."""
    found = _infra_missing_protections(
        _profile(
            falkordb_active="inactive",
            falkordb_enabled="disabled",
            falkordb_mode="falkordb",
        )
    )
    assert "falkordb_selected_not_running" in found


def test_a_selected_engine_with_no_unit_and_no_socket_alerts():
    """No unit state to read (no unit rendered, or no systemd), and no socket:
    nothing is serving the backend the lever selected."""
    found = _infra_missing_protections(
        _profile(falkordb_active=None, falkordb_socket=False, falkordb_mode="falkordb")
    )
    assert "falkordb_selected_not_running" in found


def test_a_selected_engine_serving_without_systemd_is_silent():
    """No unit state, but the socket is there: something is serving it."""
    found = _infra_missing_protections(
        _profile(falkordb_active=None, falkordb_socket=True, falkordb_mode="falkordb")
    )
    assert not [slug for slug in found if slug.startswith("falkordb")]


def test_a_selected_engine_mid_transition_is_silent():
    """activating/deactivating/reloading are transient; the profile refresh
    must not open an alert off a restart it happened to sample."""
    for state in ("activating", "deactivating", "reloading"):
        found = _infra_missing_protections(
            _profile(falkordb_active=state, falkordb_mode="falkordb")
        )
        assert not [slug for slug in found if slug.startswith("falkordb")], state


def test_a_stopped_engine_nothing_selects_is_silent():
    """mode networkx, unit disabled: the deliberate stood-down state."""
    for state in ("inactive", "failed", None):
        found = _infra_missing_protections(
            _profile(
                falkordb_active=state,
                falkordb_enabled="disabled",
                falkordb_mode="networkx",
            )
        )
        assert not [slug for slug in found if slug.startswith("falkordb")], state


def test_a_selected_engine_holds_the_all_clear():
    """Retained facts that SELECT the engine could have fed a rule, so an
    erroring collector must hold the all-clear even with the unit disabled."""
    prof = _profile(
        falkordb_active="inactive",
        falkordb_enabled="disabled",
        falkordb_mode="falkordb",
    )
    prof["sections"]["falkordb"]["status"] = "error"
    assert "falkordb" in _loop._infra_unverifiable_planes(prof)


def test_engine_stand_down_texts_say_to_deselect_it_first():
    """With `mode: falkordb`, traversal reads depend on the engine and the health
    probe goes DOWN without it, so "nothing depends on it" is false advice. Each
    text that offers a stand-down must tell the operator to move the lever
    back to networkx first."""
    for slug, text in _loop._INFRA_POSTURE_DETAIL.items():
        if not slug.startswith("falkordb"):
            continue
        assert "nothing depends on the engine" not in text, slug
        assert "mode: networkx" in text, slug
        # The rule reads a profile refreshed at boot and daily, so an operator
        # who follows the advice is still alerted until the next refresh
        # unless the text says how to take one now.
        assert "infrastructure_profile(refresh=true)" in text, slug


# ── coverage guardrails (provision-or-surface convention) ──────────────────


def test_every_rule_slug_has_detail_text():
    # The alert content is built via _INFRA_POSTURE_DETAIL[slug] — a rule slug
    # without detail text would KeyError inside the (swallowed) check. Derive
    # the producible set from the rules themselves.
    producible = set(_infra_missing_protections(_profile(**_ALL_DEFECTS)))
    # cc-tmp has a reason-branch: _ALL_DEFECTS yields the actionable slug, while
    # the CONVERGING variant is produced only when the apply marker reports
    # blocked-on-a-live-CC-session — cover that branch so both cc-tmp slugs are
    # in the producible set (and neither is an orphan detail entry).
    prof_blocked = _profile(**_ALL_DEFECTS)
    prof_blocked["sections"]["storage"]["facts"]["cc_tmp_apply_blocked_on_cc"] = True
    producible |= set(_infra_missing_protections(prof_blocked))
    # The graph engine's branches are exclusive; cover the two _ALL_DEFECTS
    # (active-without-socket) cannot reach.
    producible |= set(
        _infra_missing_protections(
            _profile(falkordb_active="failed", falkordb_enabled="enabled")
        )
    )
    producible |= set(
        _infra_missing_protections(
            _profile(falkordb_active="inactive", falkordb_mode="falkordb")
        )
    )
    # codebase-memory-mcp registered but not set up (its own section).
    prof_cbm = _profile()
    prof_cbm["sections"]["codebase_mcp"] = {
        "status": "ok",
        "facts": {"registered": True, "disabled": False, "config_present": False},
    }
    producible |= set(_infra_missing_protections(prof_cbm))
    # IO settings with no io controller for the user manager (storage fact).
    prof_io = _profile()
    prof_io["sections"]["storage"]["facts"]["user_manager_io_delegated"] = False
    producible |= set(_infra_missing_protections(prof_io))
    # A hypervisor VM disk with no IO limit key (host-plane section).
    prof_hv = _profile()
    prof_hv["sections"]["hypervisor_disks"] = {"status": "ok", "facts": {"disks": {"scsi0": {}}}}
    producible |= set(_infra_missing_protections(prof_hv))
    # Container disk IO limits by backing class: the inert note (virtual
    # storage) and both block-device alerts.
    for backing, configured, io_max in (
        ("virtual", None, None), ("block", False, "empty"), ("block", True, "empty"),
        ("block", True, "unreadable"),
    ):
        prof_cio = _profile()
        prof_cio["sections"]["io_limits"] = {"status": "ok", "facts": {"backing": backing}}
        if configured is not None:
            prof_cio["sections"]["container_disk_limits"] = {
                "status": "ok", "facts": {"configured": configured},
                "metrics": {"io_max": io_max},
            }
        producible |= set(_infra_missing_protections(prof_cio))
    assert producible == set(_loop._INFRA_POSTURE_DETAIL)


def test_resilience_facts_are_covered():
    # Provision-or-surface: every effective-fact a protection depends on must be
    # read by the posture rules, so a protection can't silently lose its
    # surfacing signal in a refactor. (Adding a NEW protection fact requires
    # extending both the rules and this list — that is the point.)
    # The list has outgrown its original memory+network scope: storage and the
    # graph engine are in here too, and the guarantee is the same for all of
    # them — a rename on either side must fail HERE rather than silently
    # disarming the rule.
    # The graph-engine "armed" predicate lives in two helpers the rule calls
    # (shared with the all-clear hold), so their source is part of the rule.
    src = "".join(
        inspect.getsource(fn)
        for fn in (
            _infra_missing_protections,
            _loop._falkordb_armed,
            _loop._falkordb_selected,
        )
    )
    for fact in (
        "cgroup_memory_swap_max",
        "oomd_user_slice_kill",
        "oomd_user_manager_monitored",
        "oomd_active",
        "pid_ceiling_effective_ok",
        "oom_score_adj_declared_ok",
        "swap_total_kb",
        "limits.memory.swap",
        "networkd_manages_default_route",
        "networkd_default_route_keepconfig",
        "network_watchdog_enabled",
        "cc_tmp_isolated",
        "cc_tmp_apply_blocked_on_cc",
        # Graph engine. These are the ONLY two keys tying the collector's output
        # to the rule; a rename on either side disarms the alert silently.
        "unit_active_state",
        "socket_present",
        "unit_enabled",
        "graphstore_mode",
    ):
        assert fact in src, f"posture rules no longer read {fact!r}"


def test_check_is_wired_into_the_tick():
    # Level-3 wiring proof: the check must have a live call site in the tick
    # pipeline, not just exist as a function.
    src = inspect.getsource(_loop)
    assert "await _check_infra_protection_posture(self._db)" in src


# ── cc-tmp apply reason-aware surfacing (converging vs actionable) ────────────


def _lxc_unisolated(**storage_extra):
    prof = _profile(cc_tmp_isolated=False, container="lxc")
    prof["sections"]["storage"]["facts"].update(storage_extra)
    return prof


def test_blocked_on_cc_surfaces_converging_slug():
    missing = _infra_missing_protections(_lxc_unisolated(cc_tmp_apply_blocked_on_cc=True))
    assert "cc_tmp_apply_blocked_on_cc" in missing
    assert "cc_tmp_shared_fs" not in missing  # not the actionable nag while converging


def test_never_attempted_falls_back_to_actionable_slug():
    # No marker yet (fact absent) → the actionable nag, not the converging one.
    missing = _infra_missing_protections(_lxc_unisolated())
    assert "cc_tmp_shared_fs" in missing
    assert "cc_tmp_apply_blocked_on_cc" not in missing


def test_terminal_skip_false_is_actionable():
    # A terminal skip (unsupported pool / verify-failed) → blocked_on_cc False → actionable.
    missing = _infra_missing_protections(_lxc_unisolated(cc_tmp_apply_blocked_on_cc=False))
    assert "cc_tmp_shared_fs" in missing
    assert "cc_tmp_apply_blocked_on_cc" not in missing


def test_isolated_true_silent_regardless_of_reason():
    prof = _profile(cc_tmp_isolated=True, container="lxc")
    prof["sections"]["storage"]["facts"]["cc_tmp_apply_blocked_on_cc"] = True
    missing = _infra_missing_protections(prof)
    assert "cc_tmp_apply_blocked_on_cc" not in missing
    assert "cc_tmp_shared_fs" not in missing


def test_both_cc_tmp_slugs_have_detail_entries():
    # Guards the KeyError trap: _check_infra_protection_posture looks up
    # _INFRA_POSTURE_DETAIL[slug] for every missing slug, so an emittable slug
    # WITHOUT a detail entry would crash the (best-effort) posture check.
    assert "cc_tmp_apply_blocked_on_cc" in _loop._INFRA_POSTURE_DETAIL
    assert "cc_tmp_shared_fs" in _loop._INFRA_POSTURE_DETAIL


# ── the Tailscale watchdog rule (gated on tailscaled, not on networkd) ────────


@pytest.mark.parametrize("state", ["", "disabled", "static"])
def test_tailscale_watchdog_absent_where_tailscaled_runs(state):
    missing = _infra_missing_protections(
        _profile(networkd_route=False, tailscaled=True, ts_watchdog=state)
    )
    assert missing == ["tailscale_watchdog_absent"]


@pytest.mark.parametrize(
    ("tailscaled", "state"),
    [
        (True, "enabled"),
        (True, "masked"),  # the operator's deliberate off switch
        (True, "masked-runtime"),  # a runtime mask, where one takes effect
        (True, None),  # unknown: silent
        (False, ""),  # no tailscaled: nothing to watch
        (None, ""),
    ],
)
def test_tailscale_watchdog_rule_silent_otherwise(tailscaled, state):
    assert "tailscale_watchdog_absent" not in _infra_missing_protections(
        _profile(tailscaled=tailscaled, ts_watchdog=state)
    )


# ── codebase-memory-mcp: a tooling gap, not a crash-resilience one ────────────

_CBM_UNSET = {"registered": True, "disabled": False, "config_present": False}


def _with_cbm(profile: dict, facts: dict) -> dict:
    profile["sections"]["codebase_mcp"] = {"status": "ok", "facts": facts}
    return profile


@pytest.mark.asyncio
async def test_codebase_alert_alone_does_not_claim_crash_resilience(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with_cbm(_profile(), _CBM_UNSET))
        await _check_infra_protection_posture(db)
        (alert,) = await _alerts(db)
        assert "codebase_mcp_registered_unconfigured" in alert["content"]
        assert "crash-resilience guarantee" not in alert["content"]
        assert "developer-tooling gap" in alert["content"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_codebase_alert_beside_a_real_protection_keeps_both_trailers(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with_cbm(_profile(swap_max=0), _CBM_UNSET))
        await _check_infra_protection_posture(db)
        (alert,) = await _alerts(db)
        assert "crash-resilience guarantee" in alert["content"]
        assert "codebase_mcp_registered_unconfigured: a developer-tooling gap" in alert["content"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_codebase_opt_out_is_silent(monkeypatch):
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with_cbm(_profile(), {**_CBM_UNSET, "disabled": True}))
        await _check_infra_protection_posture(db)
        assert await _alerts(db) == []
    finally:
        await db.close()


@pytest.mark.parametrize(
    ("slice_kill", "um", "alarm"),
    [
        (True, None, False),   # user.slice backstop configured
        (True, False, False),
        (False, True, False),  # the operative user-manager monitor is live
        (False, False, True),  # neither monitor
        (False, None, True),   # user.slice off and the user manager unknown
    ],
)
def test_oomd_alarm_fires_only_when_no_monitor_is_in_effect(slice_kill, um, alarm):
    missing = _infra_missing_protections(_profile(oomd=slice_kill, oomd_um=um))
    assert ("oomd_pressure_kill_off" in missing) is alarm


@pytest.mark.parametrize(
    ("active", "slice_kill", "um", "alarm"),
    [
        (False, True, True, True),   # oomd not running: nothing monitors, whatever is configured
        (False, False, None, True),
        (None, True, None, False),   # unknown (no systemctl): fall back to the monitor facts
        (True, True, None, False),
    ],
)
def test_oomd_not_running_is_the_alarm_whatever_is_configured(active, slice_kill, um, alarm):
    missing = _infra_missing_protections(_profile(oomd=slice_kill, oomd_um=um, oomd_active=active))
    assert ("oomd_pressure_kill_off" in missing) is alarm


@pytest.mark.parametrize(("um", "alarm"), [(True, False), (None, False), (False, True)])
def test_user_manager_unmonitored_alarm_on_explicit_false_only(um, alarm):
    missing = _infra_missing_protections(_profile(oomd=True, oomd_um=um))
    assert ("oomd_user_manager_unmonitored" in missing) is alarm


# ── cgroup IO settings with no io controller: inert, not a crash gap ─────────

_IO_SLUG = "cgroup_io_settings_inert"


def _with_io_delegated(value: object) -> dict:
    profile = _profile()
    profile["sections"]["storage"]["facts"]["user_manager_io_delegated"] = value
    return profile


@pytest.mark.parametrize(("delegated", "alarm"), [(False, True), (True, False), (None, False)])
def test_io_settings_inert_alarm_on_explicit_false_only(delegated, alarm):
    assert (_IO_SLUG in _infra_missing_protections(_with_io_delegated(delegated))) is alarm


def test_io_settings_fact_absent_is_silent():
    assert _IO_SLUG not in _infra_missing_protections(_profile())


@pytest.mark.asyncio
async def test_io_settings_alone_is_a_low_note_not_a_high_alert(monkeypatch):
    # Owner decision: informational. Alone, the rule never raises the high
    # posture alert; it is recorded as a low-priority note that still names
    # each setting and the working alternative.
    db = await _setup()
    try:
        _use_profile(monkeypatch, _with_io_delegated(False))
        await _check_infra_protection_posture(db)
        (alert,) = await _alerts(db)
        assert alert["priority"] == "low"
        assert _IO_SLUG in alert["content"]
        assert "src/genesis/cc/invoker.py" in alert["content"]
        assert "IOSchedulingClass" in alert["content"]
        assert "IOSchedulingPriority" in alert["content"]
        assert "crash-resilience guarantee" not in alert["content"]
        assert "protection(s) missing" not in alert["content"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_io_settings_beside_a_real_gap_rides_along_without_the_crash_claim(monkeypatch):
    # A real protection gap keeps the alert high; the IO note still appears in
    # the text, and is not named as a protection by the crash-resilience sentence.
    db = await _setup()
    try:
        profile = _with_io_delegated(False)
        profile["sections"]["memory"]["facts"]["cgroup_memory_swap_max"] = 0
        _use_profile(monkeypatch, profile)
        await _check_infra_protection_posture(db)
        (alert,) = await _alerts(db)
        assert alert["priority"] == "high"
        assert "container_swap_disabled" in alert["content"]
        assert _IO_SLUG in alert["content"]
        assert "crash-resilience guarantee" in alert["content"]
        assert f"{_IO_SLUG}: informational" in alert["content"]
    finally:
        await db.close()



@pytest.mark.asyncio
async def test_io_note_never_replaces_a_held_high_alert_when_its_plane_goes_unverifiable(monkeypatch):
    # Tick 1: a real gap (swap) plus the IO note -> one open high row.
    # Tick 2: the memory collector fails (facts retained, status error), so the
    # real gap is unverifiable and only the note is still computable. The hold
    # must apply exactly as it does with no findings at all: the high row stays
    # open and no low note supersedes it (the morning report reads high, not low).
    db = await _setup()
    try:
        first = _with_io_delegated(False)
        first["sections"]["memory"]["facts"]["cgroup_memory_swap_max"] = 0
        _use_profile(monkeypatch, first)
        await _check_infra_protection_posture(db)
        assert [a["priority"] for a in _open(await _alerts(db))] == ["high"]

        second = _with_io_delegated(False)
        second["sections"]["memory"]["facts"]["cgroup_memory_swap_max"] = 0
        second["sections"]["memory"]["status"] = "error"
        _use_profile(monkeypatch, second)
        await _check_infra_protection_posture(db)
        rows = await _alerts(db)
        assert [a["priority"] for a in _open(rows)] == ["high"]
        assert all(a["priority"] != "low" for a in rows)
    finally:
        await db.close()
