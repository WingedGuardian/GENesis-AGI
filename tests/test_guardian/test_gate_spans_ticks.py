"""The host Guardian's approval questions (Gates 1 and 2) span checks.

A gate is a record saved BEFORE its message is sent. Each later tick re-tests
the outage, reads Telegram once (and the relay file Genesis's own bot writes),
reminds every 4 h with the same nonce, and returns, so the heartbeat and the
post-cycle duties run on every tick. A tap acts at most once; a Deny holds for
the outage; the gate closes (its message edited) when the outage ends, Genesis
is paused, the Guardian stands down, or the host reboots.

Each tick here loads the state from disk and saves it after (a fresh oneshot
process each time); a "killed" tick skips the save, so only what the code
persisted mid-tick survives it.
"""

from __future__ import annotations

import json
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.guardian import check
from genesis.guardian.config import GuardianConfig
from genesis.guardian.diagnosis import DiagnosisEngine, DiagnosisResult, RecoveryAction
from genesis.guardian.health_signals import HealthSnapshot, PauseState, SignalResult
from genesis.guardian.state_machine import ConfirmationStateMachine, GuardianState, StateData
from tests.test_guardian._gate_driver import CHAT, FakeGateChannel, ran_ok

_SIGNALS = ("container_exists", "icmp_reachable", "health_api", "heartbeat_canary", "log_freshness")


class _Killed(BaseException):
    """The unit killing the tick mid-way: nothing after it runs, nothing is saved."""


def _ago(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()


def _diag(action=RecoveryAction.RESTART_SERVICES, cause="server process crashed") -> DiagnosisResult:
    return DiagnosisResult(
        likely_cause=cause, confidence_pct=80, evidence=[], recommended_action=action,
        reasoning="proposed", source="cc", outcome="proposed",
    )


class World:
    """One install: a state file, a fake Telegram, signals the test sets."""

    def __init__(self, tmp_path: Path, first_failure_s: float = 60.0) -> None:
        self.config = GuardianConfig()
        self.config.state_dir = str(tmp_path / "guardian-state")
        self.config.maintenance_file = str(tmp_path / "no-maintenance")
        self.config.state_path.mkdir(parents=True, exist_ok=True)
        self.path = self.config.state_path / "state.json"
        self.path.write_text(json.dumps({
            "current_state": "confirmed_dead",
            "down_alert_sent": False,
            "first_failure_at": _ago(first_failure_s),
        }))
        self.failed = {"container_exists", "health_api"}
        self.paused = False
        self.channel = FakeGateChannel()
        self.diagnose = AsyncMock(return_value=_diag())
        self.engine = MagicMock()
        self.engine.execute = AsyncMock(return_value=ran_ok())
        self.dispatcher = MagicMock()
        self.dispatcher.send = AsyncMock(return_value=True)
        self.dispatcher.send_or_queue = self.dispatcher.send
        self.git_ok = AsyncMock(return_value=True)
        self.sm: ConfirmationStateMachine | None = None

    @property
    def relay(self) -> Path:
        return self.config.shared_path / "guardian" / "taps.jsonl"

    def write_relay(self, *lines) -> None:
        self.relay.parent.mkdir(parents=True, exist_ok=True)
        self.relay.write_text(
            "".join((ln if isinstance(ln, str) else json.dumps(ln)) + "\n" for ln in lines)
        )

    def relayed(self, keyword: str, **over) -> dict:
        gate = self.on_disk()["open_gate"]
        line = {
            "update_id": 9001, "query_id": "rq1", "from_id": 42, "chat_id": CHAT,
            "message_id": gate["message_id"], "data": f"guardian:{keyword}:{gate['nonce']}",
            "ts": datetime.now(UTC).timestamp(),  # the container writes time.time()
        }
        line.update(over)
        return line

    def snapshot(self, *_a) -> HealthSnapshot:
        return HealthSnapshot(
            signals={
                n: SignalResult(n, n not in self.failed, 1.0, "x", "t") for n in _SIGNALS
            },
            pause_state=PauseState(paused=self.paused),
        )

    def load(self) -> ConfirmationStateMachine:
        sm = ConfirmationStateMachine(self.config)
        sm.load_state(self.path)
        self.channel.sm = sm
        self.sm = sm
        return sm

    def on_disk(self) -> dict:
        return json.loads(self.path.read_text())

    def patches(self):
        signals = AsyncMock(side_effect=self.snapshot)
        return (
            patch("genesis.guardian.check.collect_all_signals", signals),
            patch("genesis.guardian.check._find_telegram_channel", return_value=self.channel),
            patch("genesis.guardian.check.collect_diagnostics", AsyncMock(return_value={})),
            patch("genesis.guardian.check.write_diagnosis_result"),
            patch("genesis.guardian.check._handle_healthy", AsyncMock()),
            patch.object(DiagnosisEngine, "diagnose", self.diagnose),
            patch("genesis.guardian.git_watch.container_git_supports_revert", self.git_ok),
            patch("genesis.guardian.recovery.container_on_live", AsyncMock(return_value=False)),
        )

    async def tick(self, *, save: bool = True) -> None:
        sm = self.load()
        ps = self.patches()
        for p in ps:
            p.start()
        try:
            await check._check_cycle(
                self.config, sm, self.dispatcher, MagicMock(),
                MagicMock(diagnose=self.diagnose), self.engine,
            )
        except _Killed:
            return  # killed: nothing saved
        finally:
            for p in reversed(ps):
                p.stop()
        if save:
            sm.save_state(self.path)

    def titles(self) -> list[str]:
        return [c.args[0].title for c in self.dispatcher.send.await_args_list]



def _run_check_patches(w: World, **over):
    """run_check's own collaborators, stubbed; ``over`` replaces one by name."""
    stubs = {
        "_build_dispatcher": MagicMock(return_value=w.dispatcher),
        "_write_guardian_heartbeat": AsyncMock(),
        "_maintain_snapshots": AsyncMock(),
        "_drain_host_alert_queue": AsyncMock(),
        "_check_guard_layer_and_alert": AsyncMock(),
        "_check_pool_relief": AsyncMock(),
        "_check_container_swap_and_alert": AsyncMock(),
        "_check_storage_pool_and_alert": AsyncMock(),
        "_check_memory_and_alert": AsyncMock(),
        "_check_credential_integrity_and_alert": AsyncMock(),
        "_check_container_git_and_alert": AsyncMock(),
        "_check_repo_bundle_and_alert": AsyncMock(),
        "SnapshotManager": MagicMock(),
        "RecoveryEngine": MagicMock(return_value=w.engine),
        "read_boot_id": MagicMock(return_value=None),
        "_gateway_pause_active": MagicMock(return_value=False),
    }
    stubs.update(over)
    return stubs


async def _run_check(w: World, **over) -> dict:
    stubs = _run_check_patches(w, **over)
    with ExitStack() as stack:
        for p in w.patches():
            stack.enter_context(p)
        for name, value in stubs.items():
            stack.enter_context(patch(f"genesis.guardian.check.{name}", value))
        await check.run_check(w.config)
    return stubs


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


async def _at_gate2(w: World) -> None:
    await w.tick()  # Gate 1 sent
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()  # Gate 1 approved -> diagnosis -> Gate 2 sent
    assert w.on_disk()["open_gate"]["stage"] == "gate2"


# 1 ─────────────────────────────────────────────────────────────────────────


async def test_a_killed_tick_keeps_the_gate_and_a_new_tick_acts_on_its_tap(world: World):
    w = world
    seen_at_send: list[dict | None] = []
    real_send = w.channel.send_gate

    async def send_gate(text, nonce=None):
        seen_at_send.append(w.on_disk().get("open_gate"))  # write-ahead: on disk BEFORE the send
        return await real_send(text, nonce)

    w.channel.send_gate = send_gate
    await w.tick(save=False)  # killed right after the send: no end-of-tick save
    assert seen_at_send and seen_at_send[0] is not None
    assert seen_at_send[0]["message_id"] is None and seen_at_send[0]["stage"] == "gate1"
    gate = w.on_disk()["open_gate"]
    assert gate["message_id"] == w.channel.sends[0][2]
    assert gate["nonce"] == w.channel.sends[0][1] and len(gate["nonce"]) == 12
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()  # a fresh process: reads the same message's tap
    assert w.on_disk()["open_gate"]["stage"] == "gate2"
    assert w.diagnose.await_count == 2
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()
    w.engine.execute.assert_awaited_once()
    assert w.on_disk()["open_gate"] is None


# 2 ─────────────────────────────────────────────────────────────────────────


async def test_a_tap_on_an_old_nonce_is_answered_stale_and_acts_nothing(world: World):
    w = world
    await w.tick()
    gate1 = w.on_disk()["open_gate"]
    await _at_gate2_from_open(w)
    w.load()
    w.channel.tap("APPROVE", nonce=gate1["nonce"], message_id=gate1["message_id"], query_id="old")
    await w.tick()
    w.engine.execute.assert_not_awaited()
    assert w.on_disk()["open_gate"]["stage"] == "gate2"
    assert any(
        q == "old" and "was answered" in t and "newer question" in t for q, t in w.channel.answers
    )


async def _at_gate2_from_open(w: World) -> None:
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate2"


async def test_double_tap_and_replay_act_once(world: World):
    w = world
    await _at_gate2(w)
    w.load()
    w.channel.tap("APPROVE")
    w.channel.tap("APPROVE")  # a second tap on the same message
    await w.tick()
    for _ in range(3):  # the updates stay (no offset)
        await w.tick()
    w.engine.execute.assert_awaited_once()


# 3 ─────────────────────────────────────────────────────────────────────────


async def test_the_gate_closes_and_its_message_is_edited_when_genesis_recovers(world: World):
    w = world
    await w.tick()
    mid = w.on_disk()["open_gate"]["message_id"]
    w.failed = set()
    await w.tick()
    assert w.on_disk()["open_gate"] is None
    assert [m for m, _ in w.channel.edits] == [mid]
    assert "recovered" in w.channel.edits[0][1].lower()
    # one recovery message (the edit), not also the "Genesis recovered" alert
    assert not [t for t in w.titles() if "recovered" in t.lower()]
    w.engine.execute.assert_not_awaited()


# 4 ─────────────────────────────────────────────────────────────────────────


async def test_deny_holds_for_the_outage_across_ticks_and_the_auto_reset(world: World):
    w = world
    await w.tick()
    w.load()
    w.channel.tap("DENY")
    await w.tick()
    disk = w.on_disk()
    assert disk["open_gate"] is None and disk["denied_incident"] == disk["first_failure_at"]
    assert "denied" in w.channel.edits[-1][1].lower()
    # The outage goes on past confirmed_dead_timeout_s: the auto-reset would fire.
    disk["first_failure_at"] = disk["denied_incident"] = _ago(3600)
    w.path.write_text(json.dumps(disk))
    for _ in range(6):
        await w.tick()
    assert len(w.channel.sends) == 1 and w.diagnose.await_count == 1
    assert w.on_disk()["current_state"] == "confirmed_dead"  # no auto-reset while denied
    w.failed = w.failed | {"heartbeat_canary"}  # a signal the owner never saw fails
    await w.tick()
    assert len(w.channel.sends) == 2 and w.on_disk()["open_gate"]["stage"] == "gate1"
    w.engine.execute.assert_not_awaited()


async def test_all_alive_ends_the_deny(world: World):
    w = world
    await w.tick()
    w.load()
    w.channel.tap("DENY")
    await w.tick()
    assert w.on_disk()["denied_incident"] is not None
    w.failed = set()
    await w.tick()
    assert w.on_disk()["denied_incident"] is None


async def _denied(w: World) -> None:
    await w.tick()
    w.load()
    w.channel.tap("DENY")
    await w.tick()
    assert w.on_disk()["denied_incident"] is not None


def _no_survey(w: World):
    """The ladder's survey would contact Genesis; it answers nothing here."""
    w.config.confirmation.recheck_delay_s = 0
    return patch(
        "genesis.guardian.check.send_dialogue",
        AsyncMock(return_value=MagicMock(acknowledged=False, context="unreachable")),
    )


async def test_c4947897697_a_deny_survives_pause_and_unpause(world: World):
    """Pausing and unpausing Genesis is not a recovery: with the same signals
    still failing, the Deny holds (no new question, no new diagnosis)."""
    w = world
    await _denied(w)
    with _no_survey(w):
        w.paused = True
        await w.tick()
        await w.tick()
        w.paused = False
        for _ in range(6):
            await w.tick()
    disk = w.on_disk()
    assert disk["denied_incident"] is not None and disk["open_gate"] is None
    assert len(w.channel.sends) == 1 and w.diagnose.await_count == 1
    assert not [t for t in w.titles() if "running diagnostics" in t]
    # The container was down while paused, which re-stamped the outage start.
    # The container's held report and the gateway's reset-state compare the
    # Deny with it, so the Deny must follow, or the watchdog wipes it.
    from genesis.guardian.held_report import holds_incident

    assert disk["denied_incident"] == disk["first_failure_at"]
    assert holds_incident(disk)


async def test_c4947897697_after_unpause_a_new_signal_still_ends_the_deny(world: World):
    w = world
    await _denied(w)
    with _no_survey(w):
        w.paused = True
        await w.tick()
        w.paused = False
        await w.tick()
        w.failed = w.failed | {"heartbeat_canary"}
        for _ in range(2):
            await w.tick()
    disk = w.on_disk()
    assert disk["denied_incident"] is None
    assert disk["open_gate"] is not None and disk["open_gate"]["stage"] == "gate1"


async def test_c4947897697_after_unpause_genuine_recovery_ends_the_deny(world: World):
    w = world
    await _denied(w)
    with _no_survey(w):
        w.paused = True
        await w.tick()
        w.paused = False
        await w.tick()
        w.failed = set()
        await w.tick()
    assert w.on_disk()["denied_incident"] is None


@pytest.mark.parametrize("why", ["recovered", "paused", "earlier_outage", "stand_down"])
async def test_c4947897663_a_close_killed_at_its_edit_never_leaves_the_latch_set(
    world: World, why: str,
):
    """The latch is cleared in the same save as the close, before any Telegram
    call: a check killed at the edit never leaves the latch set with no question."""
    w = world
    await w.tick()
    disk = w.on_disk()
    assert disk["open_gate"] is not None and disk["down_alert_sent"] is True

    async def killed(*_a, **_kw):
        raise _Killed

    w.channel.edit_gate = killed
    w.channel.send_text = killed
    if why == "recovered":
        w.failed = set()
    elif why == "paused":
        w.paused = True
    elif why == "earlier_outage":
        disk["open_gate"]["incident"] = _ago(9999)
        w.path.write_text(json.dumps(disk))
    if why == "stand_down":
        with ExitStack() as stack:
            for p in w.patches():
                stack.enter_context(p)
            with pytest.raises(_Killed):
                await check._stand_down_open_gate(w.config, "maintenance")
    else:
        await w.tick(save=False)
    disk = w.on_disk()
    assert disk["open_gate"] is None
    assert disk["down_alert_sent"] is False


# 5 ─────────────────────────────────────────────────────────────────────────


async def test_the_4_h_reminder_keeps_the_nonce_and_the_original_still_counts(world: World):
    """#6007 (owner ruling 2026-12-23): no rotation. The original loses its
    buttons once the reminder is saved; a tap made on it before then is a vote
    on the same open question."""
    w = world
    await w.tick()
    old = w.on_disk()["open_gate"]
    disk = w.on_disk()
    disk["open_gate"]["last_sent_at"] = _ago(4 * 3600 + 5)
    w.path.write_text(json.dumps(disk))
    await w.tick()
    new = w.on_disk()["open_gate"]
    assert len(w.channel.sends) == 2
    assert new["nonce"] == old["nonce"] == w.channel.sends[1][1] and new["stale_nonces"] == []
    assert new["message_id"] != old["message_id"]
    assert any(m == old["message_id"] and "reminder" in t.lower() for m, t in w.channel.edits)
    assert "reminder" in w.channel.sends[1][0].lower()
    await w.tick()  # not due again
    assert len(w.channel.sends) == 2
    w.load()
    w.channel.tap("APPROVE", message_id=old["message_id"], query_id="old")
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate2"


# 6 ─────────────────────────────────────────────────────────────────────────


async def test_gate_2_approve_with_changed_facts_re_asks_with_the_new_proposal(world: World):
    w = world
    w.diagnose.return_value = _diag(RecoveryAction.REVERT_CODE)
    await _at_gate2(w)
    first = w.on_disk()["open_gate"]
    assert first["proposal"]["action"] == "REVERT_CODE"
    w.git_ok.return_value = False  # git turned unhealthy: the revert becomes a rollback
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()
    w.engine.execute.assert_not_awaited()
    second = w.on_disk()["open_gate"]
    assert second["stage"] == "gate2" and second["proposal"]["action"] == "SNAPSHOT_ROLLBACK"
    assert second["nonce"] != first["nonce"] and second["proposal"]["digest"] != first["proposal"]["digest"]
    assert any(m == first["message_id"] and "changed" in t.lower() for m, t in w.channel.edits)
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()
    w.engine.execute.assert_awaited_once()
    assert w.engine.execute.await_args.args[0].recommended_action == RecoveryAction.SNAPSHOT_ROLLBACK


async def test_gate_2_approve_with_unchanged_facts_executes_once(world: World):
    w = world
    await _at_gate2(w)
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()
    await w.tick()
    await w.tick()
    w.engine.execute.assert_awaited_once()
    assert w.engine.execute.await_args.args[0].recommended_action == RecoveryAction.RESTART_SERVICES


# 7 ─────────────────────────────────────────────────────────────────────────


async def test_a_tick_killed_during_the_second_diagnosis_resumes_it_without_re_asking(world: World):
    w = world
    calls = {"n": 0}

    async def diagnose(*_a, **_kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise _Killed()
        return _diag()

    w.diagnose.side_effect = diagnose
    await w.tick()
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()  # killed in the second diagnosis
    assert w.on_disk()["open_gate"]["stage"] == "diagnosing"
    await w.tick()  # resumes the diagnosis
    assert calls["n"] == 3
    assert w.on_disk()["open_gate"]["stage"] == "gate2"
    assert len(w.channel.sends) == 2  # Gate 1 once, Gate 2 once: Gate 1 never re-asked


# 8 ─────────────────────────────────────────────────────────────────────────


async def test_a_tick_killed_while_executing_observes_live_state_and_never_acts_twice(world: World):
    w = world
    await _at_gate2(w)
    w.engine.execute.side_effect = _Killed()
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()  # killed before the engine's checkpoint
    assert w.on_disk()["open_gate"]["stage"] == "executing"
    w.engine.execute.side_effect = None
    await w.tick()  # still down: a fresh Gate 1, never the action
    gate = w.on_disk()["open_gate"]
    assert gate["stage"] == "gate1" and len(w.channel.sends) == 3
    assert w.engine.execute.await_count == 1


async def test_a_wake_on_executing_with_genesis_back_closes_the_gate(world: World):
    w = world
    await _at_gate2(w)
    w.engine.execute.side_effect = _Killed()
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()
    w.failed = set()
    await w.tick()
    assert w.on_disk()["open_gate"] is None and len(w.channel.sends) == 2
    assert w.engine.execute.await_count == 1


async def test_the_pre_action_checkpoint_clears_the_gate(tmp_path: Path):
    from genesis.guardian.recovery import RecoveryEngine

    config = GuardianConfig()
    config.state_dir = str(tmp_path)
    config.snapshots.take_pre_recovery = False
    sm = ConfirmationStateMachine(config)
    sm.load_state(tmp_path / "state.json")
    sm.state.current_state = GuardianState.CONFIRMED_DEAD
    sm.state.open_gate = {"stage": "executing"}
    seen: list = []

    async def action(*_a):
        seen.append(json.loads((tmp_path / "state.json").read_text()).get("open_gate", "missing"))
        return False, "the action failed"

    engine = RecoveryEngine(config, sm, MagicMock(), MagicMock(send=AsyncMock()))
    with patch.object(engine, "_execute_action", action):
        await engine.execute(_diag())
    assert seen == [None]


# 9 ─────────────────────────────────────────────────────────────────────────


async def test_an_already_handled_update_id_never_acts_again(world: World):
    w = world
    await w.tick()
    w.load()
    w.channel.tap("APPROVE", update_id=777)
    await w.tick()  # acted on
    assert w.on_disk()["open_gate"]["stage"] == "gate2"
    w.load()
    w.channel.tap("APPROVE", update_id=777)  # the same update id, now naming Gate 2
    await w.tick()
    w.engine.execute.assert_not_awaited()


async def test_deny_wins_over_approve_in_one_tick(world: World):
    w = world
    await w.tick()
    w.load()
    w.channel.tap("APPROVE", update_id=1)
    w.channel.tap("DENY", update_id=2)
    await w.tick()
    disk = w.on_disk()
    assert disk["open_gate"] is None and disk["denied_incident"] is not None
    assert w.diagnose.await_count == 1


# 11 ────────────────────────────────────────────────────────────────────────


async def test_the_heartbeat_and_post_cycle_duties_run_on_every_tick_while_a_gate_is_open(
    world: World,
):
    w = world
    w.channel.sm = None
    stubs = None
    for _ in range(3):
        if stubs is None:
            stubs = await _run_check(w)
        else:
            await _run_check(
                w, _write_guardian_heartbeat=stubs["_write_guardian_heartbeat"],
                _maintain_snapshots=stubs["_maintain_snapshots"],
            )
        w.load()
    heartbeat, maintain = stubs["_write_guardian_heartbeat"], stubs["_maintain_snapshots"]
    assert heartbeat.await_count == 3 and maintain.await_count == 3
    assert w.on_disk()["open_gate"]["stage"] == "gate1"
    assert w.channel.reads == 2 and all(t <= 5 for t in w.channel.read_timeouts)


# 12 ────────────────────────────────────────────────────────────────────────


async def test_a_reboot_closes_an_open_gate_as_stood_down(world: World):
    w = world
    disk = json.loads(w.path.read_text())
    disk["boot_id"] = "boot-a"
    w.path.write_text(json.dumps(disk))
    await w.tick()
    mid = w.on_disk()["open_gate"]["message_id"]
    await _run_check(w, read_boot_id=MagicMock(return_value="boot-b"))
    assert any(m == mid and "reboot" in t.lower() for m, t in w.channel.edits)
    assert w.on_disk()["open_gate"] is None or w.on_disk()["open_gate"]["message_id"] != mid


async def test_genesis_paused_closes_an_open_gate(world: World):
    w = world
    await w.tick()
    mid = w.on_disk()["open_gate"]["message_id"]
    w.paused = True
    await w.tick()
    assert w.on_disk()["open_gate"] is None
    assert any(m == mid and "paused" in t.lower() for m, t in w.channel.edits)


@pytest.mark.parametrize("kind", ["maintenance", "gateway"])
async def test_a_stand_down_closes_an_open_gate(world: World, kind: str):
    w = world
    await w.tick()
    mid = w.on_disk()["open_gate"]["message_id"]
    if kind == "maintenance":
        Path(w.config.maintenance_file).write_text("")
    stubs = await _run_check(w, _gateway_pause_active=MagicMock(return_value=kind == "gateway"))
    hb = stubs["_write_guardian_heartbeat"]
    hb.assert_awaited_once()
    assert w.on_disk()["open_gate"] is None
    assert any(m == mid and "stood down" in t.lower() for m, t in w.channel.edits)


# 13 ────────────────────────────────────────────────────────────────────────


def test_a_state_file_without_the_new_keys_loads_as_today():
    data = StateData.from_dict({"current_state": "confirmed_dead", "down_alert_sent": True})
    assert data.open_gate is None and data.denied_incident is None
    assert data.denied_signals is None and data.handled_updates == []
    assert StateData.from_dict({"open_gate": "garbage", "handled_updates": "x"}).open_gate is None
    assert StateData.from_dict({"open_gate": {"stage": "gate9"}}).open_gate is None


def test_without_an_open_gate_the_auto_reset_runs_as_today(tmp_path: Path):
    config = GuardianConfig()
    sm = ConfirmationStateMachine(config)
    sm._state = StateData.from_dict({
        "current_state": "confirmed_dead", "down_alert_sent": True,
        "first_failure_at": _ago(3600),
    })
    w = World(tmp_path)
    w.failed = {"health_api"}
    t = sm.process(w.snapshot())
    assert t.new_state == GuardianState.HEALTHY and "auto-reset" in t.reason


def test_an_open_gate_or_a_deny_skips_the_auto_reset(tmp_path: Path):
    w = World(tmp_path)
    for field, value in (("open_gate", {"stage": "gate1"}), ("denied_incident", "same")):
        sm = ConfirmationStateMachine(GuardianConfig())
        first = _ago(3600)
        sm._state = StateData.from_dict({
            "current_state": "confirmed_dead", "first_failure_at": first,
        })
        setattr(sm._state, field, first if value == "same" else value)
        t = sm.process(w.snapshot())
        assert t.new_state == GuardianState.CONFIRMED_DEAD, field


# extra: the re-check's probe fails, and the typed reply ─────────────────────


async def test_a_typed_reply_to_the_gate_counts_once(world: World):
    w = world
    await w.tick()
    w.load()
    w.channel.reply("APPROVE")
    w.channel.reply("APPROVE", message_id=1)  # a reply to another message
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate2"
    await w.tick()  # the reply is still returned (no offset): never Gate 2's answer
    w.engine.execute.assert_not_awaited()
    assert w.diagnose.await_count == 2


# ── review fixes (the 3-way split, ego 60496c85) ────────────────────────────


def _saves(w: World) -> list:
    """Every state write in a tick, as the open_gate stage it carried."""
    seen: list = []
    real = ConfirmationStateMachine.save_state

    def save(self, path):
        seen.append((self.state.open_gate or {}).get("stage"))
        return real(self, path)

    return seen, patch.object(ConfirmationStateMachine, "save_state", save)


async def test_s1_a_failed_re_check_closes_gate_2_says_so_once_and_asks_again(world: World):
    w = world
    w.diagnose.return_value = _diag(RecoveryAction.REVERT_CODE)
    await _at_gate2(w)
    mid = w.on_disk()["open_gate"]["message_id"]
    w.git_ok.side_effect = RuntimeError("probe broke")
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()
    disk = w.on_disk()
    assert disk["open_gate"] is None and disk["down_alert_sent"] is False
    assert any(m == mid for m, _ in w.channel.edits)
    crit = [t for t in w.titles() if "check before your approved action failed" in t]
    assert len(crit) == 1
    w.engine.execute.assert_not_awaited()


def test_s3_an_unreadable_saved_gate_clears_the_latch_so_the_next_check_asks(caplog):
    data = StateData.from_dict({"down_alert_sent": True, "open_gate": {"stage": "gate9"}})
    assert data.open_gate is None and data.down_alert_sent is False
    assert "unreadable" in caplog.text
    kept = StateData.from_dict({"down_alert_sent": True})
    assert kept.down_alert_sent is True  # no key: today's behaviour


def _allow(w: World, users: str) -> None:
    creds = w.config.shared_path / "guardian" / "telegram_creds.env"
    creds.parent.mkdir(parents=True, exist_ok=True)
    creds.write_text(f"TELEGRAM_ALLOWED_USERS={users}\n")


async def test_ruling_only_listed_users_count_when_the_list_is_set(world: World):
    w = world
    _allow(w, "42,43")
    await w.tick()
    w.load()
    tap = w.channel.tap("APPROVE", query_id="stranger")
    tap["from_id"] = 7
    reply = w.channel.reply("APPROVE")
    reply["from_id"] = 7
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate1" and w.diagnose.await_count == 1
    assert ("stranger", "Not authorised.") in w.channel.answers
    w.load()
    w.channel.tap("APPROVE")  # from 42
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate2"


async def test_ruling_without_a_list_any_tap_in_the_chat_counts(world: World):
    w = world
    await w.tick()
    w.load()
    w.channel.tap("APPROVE")["from_id"] = 7
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate2"


async def test_fix4_the_executing_wake_replaces_the_gate_in_one_write(world: World):
    w = world
    await _at_gate2(w)
    w.engine.execute.side_effect = _Killed()
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()
    w.engine.execute.side_effect = None
    seen, spy = _saves(w)
    w.load()
    w.sm._path = w.path
    with spy:
        await w.tick()
    assert None not in seen, seen  # never a write with no question while still down
    assert w.on_disk()["open_gate"]["stage"] == "gate1"


async def test_fix4_a_changed_proposal_replaces_gate_2_in_one_write(world: World):
    w = world
    w.diagnose.return_value = _diag(RecoveryAction.REVERT_CODE)
    await _at_gate2(w)
    w.git_ok.return_value = False
    seen, spy = _saves(w)
    w.load()
    w.channel.tap("APPROVE")
    with spy:
        await w.tick()
    assert None not in seen, seen
    assert w.on_disk()["open_gate"]["proposal"]["action"] == "SNAPSHOT_ROLLBACK"


async def test_fix4_an_escalation_after_gate_1_is_sent_before_the_question_is_dropped(
    world: World,
):
    w = world
    await w.tick()
    disk = w.on_disk()
    disk["recovery_attempts"] = w.config.recovery.max_escalations  # Gate 2 would escalate
    w.path.write_text(json.dumps(disk))
    on_disk_at_escalation: list = []

    async def escalate(diagnosis, **_kw):
        on_disk_at_escalation.append(w.on_disk()["open_gate"])
        return ran_ok()

    w.engine.execute.side_effect = escalate
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()
    assert on_disk_at_escalation and on_disk_at_escalation[0] is not None
    assert w.on_disk()["open_gate"] is None


async def test_fix5_a_failed_reminder_send_leaves_the_old_message_alone(tmp_path: Path):
    w = World(tmp_path)
    w.channel = FakeGateChannel(fail_sends_at=(1,))
    await w.tick()
    disk = w.on_disk()
    disk["open_gate"]["last_sent_at"] = _ago(4 * 3600 + 5)
    w.path.write_text(json.dumps(disk))
    await w.tick()
    assert not [e for e in w.channel.edits if "reminder" in e[1].lower()]


async def test_fix6_a_changed_destination_rotates_the_nonce_and_leaves_the_old_message_alone(
    world: World,
):
    w = world
    await w.tick()
    old = w.on_disk()["open_gate"]
    w.channel.dest_fingerprint = "another-dest"
    await w.tick()
    new = w.on_disk()["open_gate"]
    assert new["nonce"] != old["nonce"] and old["nonce"] in new["stale_nonces"]
    assert new["message_id"] != old["message_id"]
    # Telegram message ids are per chat: editing the old id through the new
    # chat could overwrite an unrelated message there. A tap on the old
    # message is never read, and its nonce is stale anyway.
    assert not any(m == old["message_id"] for m, _ in w.channel.edits)


async def test_fix7a_a_re_check_that_finds_update_lock_says_the_guardian_waits(world: World):
    from dataclasses import replace

    from genesis.guardian import live_drop

    w = world
    calls = {"n": 0}

    async def hold(_config, diagnosis):
        calls["n"] += 1
        if calls["n"] < 3:
            return diagnosis
        return replace(
            diagnosis, recommended_action=RecoveryAction.ESCALATE,
            escalation=live_drop.WAITING_ON_LOCK,
        )

    with patch("genesis.guardian.check.live_drop.hold_for_lock", hold):
        await _at_gate2(w)
        mid = w.on_disk()["open_gate"]["message_id"]
        w.load()
        w.channel.tap("APPROVE")
        await w.tick()
    closed = [t for m, t in w.channel.edits if m == mid][0]
    assert "update.lock" in closed and "no automated action is left" not in closed


def test_fix8_the_state_file_is_written_owner_only(tmp_path: Path):
    import os

    old = os.umask(0o022)
    try:
        sm = ConfirmationStateMachine(GuardianConfig())
        assert sm.save_state(tmp_path / "state.json")
    finally:
        os.umask(old)
    assert (tmp_path / "state.json").stat().st_mode & 0o777 == 0o600


# ── the relay Genesis's own bot writes (shared/guardian/taps.jsonl) ─────────


async def test_relay_a_valid_relayed_approve_acts(world: World):
    w = world
    await w.tick()
    w.write_relay(w.relayed("APPROVE"))
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate2"


@pytest.mark.parametrize(
    "bad",
    [
        {"data": "guardian:APPROVE:0123456789ab"},  # another nonce
        {"chat_id": -100999},
        {"from_id": 7},  # not on the allowed list
        {"update_id": "9001"},  # wrong shape
        {"data": "guardian:APPROVE"},  # the old form
        {"data": "guardian:READ:{nonce}"},  # a later PR's button
    ],
)
async def test_relay_a_wrong_line_is_ignored(world: World, bad: dict):
    w = world
    _allow(w, "42,43")
    await w.tick()
    nonce = w.on_disk()["open_gate"]["nonce"]
    line = w.relayed("APPROVE", **{
        k: (v.format(nonce=nonce) if isinstance(v, str) else v) for k, v in bad.items()
    })
    w.write_relay("{not json", line)
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate1" and w.diagnose.await_count == 1


def _at_name_chat(w: World) -> None:
    """The Guardian chat set as @name: the config has no numeric id to compare
    a relayed line with, but the send's response named the chat."""
    w.channel.chat_matches_id = lambda _chat_id: False
    w.channel.last_gate_chat_id = CHAT


async def test_c4951179932_an_at_name_chat_accepts_a_relayed_tap_from_the_chat_it_was_sent_to(
    world: World,
):
    w = world
    _at_name_chat(w)
    await w.tick()
    assert w.on_disk()["open_gate"]["chat_id"] == CHAT  # saved, and reloaded next tick
    w.write_relay(w.relayed("APPROVE"))
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate2"


async def test_c4951179932_an_at_name_chat_still_refuses_a_relayed_tap_from_another_chat(
    world: World,
):
    w = world
    _at_name_chat(w)
    await w.tick()
    w.write_relay(w.relayed("APPROVE", chat_id=-100999))
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate1" and w.diagnose.await_count == 1


@pytest.mark.parametrize("configured_ok", [True, False])
async def test_c4951179932_a_gate_saved_without_a_chat_id_matches_the_config_as_before(
    world: World, configured_ok: bool,
):
    """A record written before the chat id was kept: the configured chat
    decides, as it did (a numeric config matches; an @name one cannot)."""
    w = world
    await w.tick()
    disk = w.on_disk()
    disk["open_gate"].pop("chat_id", None)
    w.path.write_text(json.dumps(disk))
    w.channel.chat_matches_id = lambda chat_id: configured_ok and chat_id == CHAT
    w.write_relay(w.relayed("APPROVE"))
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == ("gate2" if configured_ok else "gate1")


def test_c4951179932_the_gate_chat_id_survives_save_and_reload():
    gate = {
        "stage": "gate1", "nonce": "0123456789ab", "message_id": 7, "chat_id": CHAT,
        "incident": _ago(60), "text": "q", "failing": ["health_api"],
    }
    data = StateData.from_dict({"current_state": "confirmed_dead", "open_gate": gate})
    again = StateData.from_dict(json.loads(json.dumps(data.to_dict())))
    assert again.open_gate["chat_id"] == CHAT
    # An unreadable chat id is only a lost matching hint: the question stays
    # open and the relay falls back to the configured chat.
    for bad in ("-1001234567890", True, 1.5):
        kept = StateData.from_dict({"open_gate": {**gate, "chat_id": bad}})
        assert kept.open_gate is not None, bad
        assert kept.open_gate["chat_id"] is None, bad


async def test_c4951179940_a_deny_covers_every_signal_the_question_or_the_deny_tick_showed(
    world: World,
):
    """S8: a flapping signal the owner was shown does not re-ask. The question
    opens with container_exists and health_api failing; health_api recovers
    before the Deny; when it fails again the hold stays. A signal neither
    showed (heartbeat_canary) asks again. Documents the behaviour as built."""
    w = world
    await w.tick()
    assert sorted(w.on_disk()["open_gate"]["failing"]) == ["container_exists", "health_api"]
    w.failed = {"container_exists"}
    await w.tick()
    w.load()
    w.channel.tap("DENY")
    await w.tick()
    disk = w.on_disk()
    assert disk["open_gate"] is None and disk["denied_incident"] is not None
    assert disk["denied_signals"] == ["container_exists", "health_api"]
    w.failed = {"container_exists", "health_api"}
    for _ in range(3):
        await w.tick()
    assert w.on_disk()["denied_incident"] is not None and len(w.channel.sends) == 1
    w.failed = w.failed | {"heartbeat_canary"}
    await w.tick()
    disk = w.on_disk()
    assert disk["denied_incident"] is None
    assert disk["open_gate"] is not None and disk["open_gate"]["stage"] == "gate1"
    assert len(w.channel.sends) == 2


async def test_relay_an_already_handled_update_id_is_ignored(world: World):
    w = world
    await w.tick()
    w.load()
    w.channel.tap("APPROVE", update_id=777)
    await w.tick()  # acted on via the direct read
    gate2 = w.on_disk()["open_gate"]
    w.write_relay(w.relayed("APPROVE", update_id=777, data=f"guardian:APPROVE:{gate2['nonce']}"))
    await w.tick()
    w.engine.execute.assert_not_awaited()


async def test_relay_the_same_tap_by_both_routes_acts_once(world: World):
    w = world
    await _at_gate2(w)
    w.load()
    first = w.channel.tap("APPROVE")
    w.write_relay(w.relayed("APPROVE", update_id=first["update_id"]))
    for _ in range(3):
        await w.tick()
    w.engine.execute.assert_awaited_once()


async def test_relay_a_later_relayed_deny_beats_an_earlier_direct_approve(world: World):
    w = world
    await w.tick()
    w.load()
    w.channel.tap("APPROVE", update_id=1)
    w.write_relay(w.relayed("DENY", update_id=2))
    await w.tick()
    disk = w.on_disk()
    assert disk["open_gate"] is None and disk["denied_incident"] is not None


@pytest.mark.parametrize("route", ["direct", "relayed"])
async def test_relay_a_deny_wins_over_a_later_approve(world: World, route: str):
    """Owner ruling: a DENY in the same check wins even over a later APPROVE,
    relayed or direct, so a slip onto Approve after a Deny never runs a
    recovery."""
    w = world
    await w.tick()
    w.load()
    w.write_relay(w.relayed("DENY", update_id=5))
    if route == "direct":
        w.channel.tap("APPROVE", update_id=6)
    else:
        w.write_relay(w.relayed("DENY", update_id=5), w.relayed("APPROVE", update_id=6))
    await w.tick()
    disk = w.on_disk()
    assert disk["open_gate"] is None and disk["denied_incident"] is not None
    w.engine.execute.assert_not_awaited()


async def test_relay_a_line_for_an_answered_nonce_never_acts(world: World):
    """Once a decision acted (a new question, a new nonce), a later line for that nonce,
    even with a higher update id, never acts: the decision stands."""
    w = world
    await w.tick()
    gate1 = w.on_disk()["open_gate"]
    w.write_relay(w.relayed("APPROVE", update_id=10))
    await w.tick()
    gate2 = w.on_disk()["open_gate"]
    assert gate2["stage"] == "gate2" and gate2["nonce"] != gate1["nonce"]
    late = w.relayed(
        "DENY", update_id=11, message_id=gate1["message_id"],
        data=f"guardian:DENY:{gate1['nonce']}",
    )
    w.write_relay(w.relayed("APPROVE", update_id=10, message_id=gate1["message_id"],
                            data=f"guardian:APPROVE:{gate1['nonce']}"), late)
    for _ in range(2):
        await w.tick()
    disk = w.on_disk()
    assert disk["open_gate"]["stage"] == "gate2" and disk["denied_incident"] is None


async def test_relay_the_host_never_writes_the_relay_file(world: World):
    w = world
    await w.tick()
    gate = w.on_disk()["open_gate"]
    w.write_relay(
        "{torn", w.relayed("APPROVE", update_id=3, data="guardian:APPROVE:0123456789ab"),
        w.relayed("APPROVE", update_id=4),
    )
    before = (w.relay.read_bytes(), w.relay.stat().st_mtime_ns, w.relay.stat().st_ino)
    for _ in range(2):
        await w.tick()
    after = (w.relay.read_bytes(), w.relay.stat().st_mtime_ns, w.relay.stat().st_ino)
    assert before == after
    assert w.on_disk()["open_gate"]["nonce"] != gate["nonce"]  # it was read and acted on
    assert sorted(p.name for p in w.relay.parent.iterdir()) == ["taps.jsonl"]


async def test_relay_the_file_is_reopened_each_check_after_a_rename(world: World):
    """The container prunes by an atomic rename: the next check reads the new file."""
    w = world
    await w.tick()
    w.write_relay(w.relayed("APPROVE", update_id=20, chat_id=-100999))  # another chat
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate1"
    fresh = w.relay.with_name("taps.jsonl.new")
    fresh.write_text(json.dumps(w.relayed("APPROVE", update_id=21)) + "\n")
    fresh.replace(w.relay)
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate2"


async def test_relay_the_restart_race_tap_arrives_only_by_relay_and_acts_once(world: World):
    """The owner tapped while Genesis's bot was down; the restarted bot took the
    queued update before the Guardian's read (2026-12-09), so the direct read
    never sees it (409 or nothing). It reaches the Guardian through the relay."""
    w = world
    await _at_gate2(w)
    w.channel.updates.clear()
    w.channel.conflict = True
    w.write_relay(w.relayed("APPROVE", update_id=8123))
    await w.tick()
    await w.tick()  # the line is still in the file
    w.engine.execute.assert_awaited_once()


@pytest.mark.parametrize("kind", ["fifo", "symlink"])
async def test_relay_a_fifo_or_symlink_is_never_read(world: World, kind: str):
    import os

    w = world
    await w.tick()
    w.relay.parent.mkdir(parents=True, exist_ok=True)
    if kind == "fifo":
        os.mkfifo(w.relay)
    else:
        target = w.relay.parent / "elsewhere.jsonl"
        target.write_text(json.dumps(w.relayed("APPROVE")) + "\n")
        w.relay.symlink_to(target)
    await w.tick()  # never hangs, never follows
    assert w.on_disk()["open_gate"]["stage"] == "gate1"


async def test_fix4_an_escalation_at_gate_2_is_sent_before_the_question_is_dropped(
    world: World,
):
    w = world
    await _at_gate2(w)
    mid = w.on_disk()["open_gate"]["message_id"]
    disk = w.on_disk()
    disk["recovery_attempts"] = w.config.recovery.max_escalations  # the re-check escalates
    w.path.write_text(json.dumps(disk))
    on_disk_at_escalation: list = []

    async def escalate(diagnosis, **_kw):
        on_disk_at_escalation.append(w.on_disk()["open_gate"])
        return ran_ok()

    w.engine.execute.side_effect = escalate
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()
    assert on_disk_at_escalation and on_disk_at_escalation[0] is not None
    assert w.on_disk()["open_gate"] is None
    assert any(m == mid and "Not run" in t for m, t in w.channel.edits)


def test_a_malformed_owner_id_never_breaks_parsing():
    """One bad entry in TELEGRAM_ALLOWED_USERS (a superscript digit passes
    str.isdigit() but not int()) must not raise: a raise here would end every
    check while a question is open."""
    from genesis.guardian import gate_record

    assert gate_record.parse_allowed("42,\u00b2, 7 ,x") == frozenset({42, 7})
    assert gate_record.parse_allowed("\u00b2") is None


def test_an_owner_list_with_no_usable_id_warns_without_the_value(world: World, caplog):
    """Every entry malformed: taps count by chat alone, said in the log,
    which never carries the raw list (it names the owner)."""
    from genesis.guardian.check import _allowed_users

    _allow(world, "²³")
    with caplog.at_level("WARNING", logger="genesis.guardian.check"):
        assert _allowed_users(world.config) is None
    assert "no usable id" in caplog.text
    assert "²" not in caplog.text


# ── round 4 ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["maintenance", "gateway"])
async def test_c4954445787_a_stand_down_found_mid_check_ends_the_check(world: World, kind: str):
    """A host stand-down seen while servicing the question ends the check: no
    re-diagnosis and no second question in the same check."""
    w = world
    await w.tick()
    if kind == "maintenance":
        Path(w.config.maintenance_file).write_text("")
    with patch("genesis.guardian.check._gateway_pause_active", return_value=kind == "gateway"):
        await w.tick()
    assert w.on_disk()["open_gate"] is None
    assert w.diagnose.await_count == 1
    assert len(w.channel.sends) == 1


async def test_c4954445796_a_saved_lock_wait_wins_over_the_executing_reopen(world: World):
    w = world
    await _at_gate2(w)

    async def lock_then_killed(*_a, **_kw):
        w.sm.state.waiting_on_update_lock = True
        w.sm.mark_down_alert_sent()
        w.sm.persist()
        raise _Killed

    w.engine.execute.side_effect = lock_then_killed
    w.load()
    w.channel.tap("APPROVE")
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "executing"
    wait = AsyncMock(return_value=False)
    with patch("genesis.guardian.check._wait_tick", wait):
        await w.tick()
    wait.assert_awaited()
    assert w.on_disk()["open_gate"] is None
    assert len(w.channel.sends) == 2


async def test_c4954445800_provisioning_waits_while_a_question_is_open(world: World):
    w = world
    stubs = await _run_check(w)
    pool = stubs["_check_storage_pool_and_alert"]
    assert pool.await_args.kwargs["genesis_down"] is False
    w.load()
    w.channel.tap("DENY")
    stubs = await _run_check(w)  # the check that closes it
    assert w.on_disk()["open_gate"] is None
    assert stubs["_check_storage_pool_and_alert"].await_args.kwargs["genesis_down"] is False
    stubs = await _run_check(w)  # the first check after it closed
    assert stubs["_check_storage_pool_and_alert"].await_args.kwargs["genesis_down"] is True


def _reminder_due_on_disk(w: World) -> dict:
    disk = w.on_disk()
    disk["open_gate"]["last_sent_at"] = _ago(4 * 3600 + 5)
    w.path.write_text(json.dumps(disk))
    return disk["open_gate"]


async def test_c4954445827_a_failed_reminder_keeps_the_delivered_question_answerable(
    tmp_path: Path,
):
    w = World(tmp_path)
    w.channel = FakeGateChannel(fail_sends_at=(1,))
    await w.tick()
    old = _reminder_due_on_disk(w)
    await w.tick()  # the reminder's send fails
    gate = w.on_disk()["open_gate"]
    assert (gate["nonce"], gate["message_id"]) == (old["nonce"], old["message_id"])
    w.load()
    w.channel.tap("DENY", nonce=old["nonce"], message_id=old["message_id"])
    await w.tick()
    assert w.on_disk()["denied_incident"] is not None


async def test_c4954501046_a_reminder_delivered_on_a_retry_edits_the_original(tmp_path: Path):
    w = World(tmp_path)
    w.channel = FakeGateChannel(fail_sends_at=(1,))
    await w.tick()
    old = _reminder_due_on_disk(w)
    await w.tick()  # fails
    await w.tick()  # retried, delivered
    assert len(w.channel.sends) == 3 and w.channel.sends[2][2] is not None
    assert any(m == old["message_id"] and "reminder" in t.lower() for m, t in w.channel.edits)


@pytest.mark.parametrize("cause", ["x" * 6000, "<" * 6000], ids=["plain", "escaped"])
def test_c4954501007_gate_1_fits_telegram_with_a_long_cause(cause: str):
    from genesis.guardian.check import _display_text, _gate1_text, _utf16_units

    text = _gate1_text("container_exists, health_api", cause)
    assert _utf16_units(_display_text(text)) <= 4096
    assert "(cut)" in text


async def test_c4954501018_a_failed_save_sends_no_deny_ack_and_no_closed_edit(world: World):
    w = world
    await w.tick()
    w.load()
    w.channel.tap("DENY")
    with patch.object(ConfirmationStateMachine, "persist", return_value=False):
        await w.tick()
    assert not any("denied" in t.lower() for _m, t in w.channel.edits)
    assert not any("Denied" in t for _q, t in w.channel.answers)
    assert w.on_disk()["open_gate"]["stage"] == "gate1"
    await w.tick()
    assert w.on_disk()["open_gate"] is None and w.on_disk()["denied_incident"] is not None


async def test_c4954501029_a_failed_write_ahead_sends_no_prompt(world: World):
    w = world
    with patch.object(ConfirmationStateMachine, "persist", return_value=False):
        await w.tick()
    assert w.channel.sends == []
    assert any("could not send" in t for t in w.titles())


def test_c4954501066_a_non_string_stage_is_no_question():
    from genesis.guardian import gate_record

    assert gate_record.clean_gate({"stage": []}) is None
    data = StateData.from_dict(
        {"open_gate": {"stage": []}, "recovery_attempts": 2, "denied_incident": "t"}
    )
    assert data.open_gate is None
    assert data.recovery_attempts == 2 and data.denied_incident == "t"


async def test_c4954501018_a_failed_save_of_gate_2_approve_runs_nothing_and_reads_it_again(
    world: World,
):
    w = world
    await _at_gate2(w)
    w.load()
    w.channel.tap("APPROVE")
    real = ConfirmationStateMachine.persist
    with patch.object(ConfirmationStateMachine, "persist", return_value=False):
        await w.tick()
    w.engine.execute.assert_not_awaited()
    assert w.on_disk()["open_gate"]["stage"] == "gate2"
    with patch.object(ConfirmationStateMachine, "persist", real):
        await w.tick()
    w.engine.execute.assert_awaited_once()


_WAIT = {
    "waiting_on_update_lock": True, "waiting_since": "w", "frozen_gate_sent": True,
    "gate_attempt_at": "g", "frozen_approved_at": "f", "down_alert_sent": True,
}


async def test_review_sf1_a_failed_close_save_keeps_the_lock_wait(world: World):
    w = world
    await w.tick()
    sm = w.load()
    for k, v in _WAIT.items():
        setattr(sm.state, k, v)
    with patch.object(ConfirmationStateMachine, "persist", return_value=False):
        assert await check._close_gate(sm, w.channel, "x", clear_latch=True) is False
    assert {k: getattr(sm.state, k) for k in _WAIT} == _WAIT
    assert sm.state.open_gate is not None


async def test_review_sf1_a_stand_down_with_a_failed_save_writes_nothing_more(world: World):
    w = world
    await w.tick()
    saves = MagicMock(return_value=True)
    with ExitStack() as stack:
        for p in w.patches():
            stack.enter_context(p)
        stack.enter_context(patch.object(ConfirmationStateMachine, "persist", return_value=False))
        stack.enter_context(patch.object(ConfirmationStateMachine, "save_state", saves))
        await check._stand_down_open_gate(w.config, "maintenance")
    saves.assert_not_called()
    assert w.on_disk()["open_gate"] is not None


async def test_review_sf2_a_failed_save_after_a_failed_diagnosis_sends_no_alert(world: World):
    w = world
    await w.tick()
    disk = w.on_disk()
    disk["open_gate"]["stage"] = "diagnosing"
    w.path.write_text(json.dumps(disk))
    w.diagnose.side_effect = RuntimeError("diagnosis broke")
    with patch.object(ConfirmationStateMachine, "persist", return_value=False):
        await w.tick(save=False)
    assert not [t for t in w.titles() if "diagnosis after your approval failed" in t]


async def test_review_sf2_a_failed_save_after_a_gate_2_escalation_leaves_the_message(
    world: World,
):
    from dataclasses import replace

    from genesis.guardian import live_drop

    w = world
    calls = {"n": 0}

    async def hold(_config, diagnosis):
        calls["n"] += 1
        if calls["n"] < 3:
            return diagnosis
        return replace(
            diagnosis, recommended_action=RecoveryAction.ESCALATE,
            escalation=live_drop.WAITING_ON_LOCK,
        )

    with patch("genesis.guardian.check.live_drop.hold_for_lock", hold):
        await _at_gate2(w)
        mid = w.on_disk()["open_gate"]["message_id"]
        w.load()
        w.channel.tap("APPROVE")
        with patch.object(ConfirmationStateMachine, "persist", return_value=False):
            await w.tick(save=False)
    assert not [t for m, t in w.channel.edits if m == mid]


async def test_review_sf2_a_failed_save_of_answered_taps_answers_nothing(world: World):
    w = world
    _allow(w, "7")
    await w.tick()
    w.load()
    w.channel.tap("APPROVE")  # from an unlisted user
    with patch.object(ConfirmationStateMachine, "persist", return_value=False):
        await w.tick(save=False)
    assert w.channel.answers == []
    await w.tick()
    assert any("Not authorised" in t for _q, t in w.channel.answers)


async def test_review_note1_a_failed_save_of_gate_1_approve_keeps_gate_1(world: World):
    w = world
    await w.tick()
    w.load()
    w.channel.tap("APPROVE")
    with patch.object(ConfirmationStateMachine, "persist", return_value=False):
        await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate1"
    assert w.diagnose.await_count == 1


# ── #6007: a tap counts by the open question's nonce; failed saves restore ──


@pytest.mark.parametrize("lost", [0, 1], ids=["first-send", "retry"])
async def test_6007_a_tap_on_a_delivered_but_unrecorded_question_is_acted_on(
    tmp_path: Path, lost: int,
):
    """Telegram delivered the question, but its message id never came back (a
    timeout after delivery). The next check sends it again with the SAME nonce;
    a tap on the first message is a vote on the same question."""
    w = World(tmp_path)
    w.channel = FakeGateChannel(fail_sends_at=(0,) if lost else (), lost_ids_at=(lost,))
    for _ in range(lost + 1):
        await w.tick()
    lost_mid = w.channel.sends[lost][2]
    assert lost_mid is not None and w.on_disk()["open_gate"]["message_id"] is None
    await w.tick()  # sent again and recorded
    gate = w.on_disk()["open_gate"]
    assert gate["message_id"] not in (None, lost_mid)
    assert w.channel.sends[lost][1] == gate["nonce"]
    w.load()
    w.channel.tap("APPROVE", message_id=lost_mid, query_id="lost")
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate2"
    assert not any(q == "lost" and "no longer open" in t for q, t in w.channel.answers)


async def test_6007_a_reminder_keeps_the_open_nonce_and_a_tap_on_it_counts(tmp_path: Path):
    """The reminder carries the open nonce (no rotation), so a tap on it counts
    even when its message id was never saved."""
    w = World(tmp_path)
    w.channel = FakeGateChannel(lost_ids_at=(1,))
    await w.tick()
    old = _reminder_due_on_disk(w)
    await w.tick()  # the reminder is delivered; its id never comes back
    _text, nonce, reminder_mid = w.channel.sends[1]
    assert nonce == old["nonce"] and reminder_mid != old["message_id"]
    w.load()
    w.channel.tap("DENY", message_id=reminder_mid, query_id="rem")
    await w.tick()
    assert w.on_disk()["denied_incident"] is not None
    assert not any(q == "rem" and "no longer open" in t for q, t in w.channel.answers)


async def test_6007_a_tap_with_any_other_nonce_is_still_refused(world: World):
    w = world
    await w.tick()
    w.load()
    w.channel.tap("APPROVE", nonce="0123456789ab", query_id="other")
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate1" and w.diagnose.await_count == 1
    assert any(q == "other" and "no longer open" in t for q, t in w.channel.answers)


async def test_6007_gate_1_and_gate_2_never_share_a_nonce(world: World):
    """The Gate 1 tap can never authorise Gate 2: each question has its own."""
    w = world
    await w.tick()
    gate1 = w.on_disk()["open_gate"]
    await _at_gate2_from_open(w)
    gate2 = w.on_disk()["open_gate"]
    assert gate2["nonce"] != gate1["nonce"] and gate1["nonce"] in gate2["answered_nonces"]
    w.load()
    w.channel.tap("APPROVE", nonce=gate1["nonce"], message_id=gate2["message_id"])
    await w.tick()
    w.engine.execute.assert_not_awaited()


async def test_6007_a_relayed_tap_on_the_open_nonce_counts_from_any_message(world: World):
    w = world
    await w.tick()
    w.write_relay(w.relayed("APPROVE", message_id=1))  # another message showing the question
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate2"


async def test_6007_a_failed_save_after_a_gate_2_escalation_keeps_the_question_on_disk(
    world: World,
):
    """The end-of-check save must not write the question away: the unspent tap
    is read at the next check, which escalates again and closes the message.
    (A wait on update.lock is the exception: see the next test.)"""
    from dataclasses import replace

    w = world
    calls = {"n": 0}

    async def hold(_config, diagnosis):
        calls["n"] += 1
        if calls["n"] < 3:
            return diagnosis
        return replace(diagnosis, recommended_action=RecoveryAction.ESCALATE, escalation="")

    with patch("genesis.guardian.check.live_drop.hold_for_lock", hold):
        await _at_gate2(w)
        mid = w.on_disk()["open_gate"]["message_id"]
        w.load()
        w.channel.tap("APPROVE")
        with patch.object(ConfirmationStateMachine, "persist", return_value=False):
            await w.tick()  # the end-of-check save still runs
        assert w.on_disk()["open_gate"]["stage"] == "gate2"
        await w.tick()
    assert w.on_disk()["open_gate"] is None
    assert any(m == mid and "Not run" in t for m, t in w.channel.edits)


async def test_6007_a_failed_save_after_a_gate_2_wait_never_runs_the_old_tap(world: World):
    """A wait on update.lock owns the episode once it is marked: its alert
    promised a fresh diagnosis and question when the lock frees. A failed save
    after it must not put the question back, or the old Approve tap would run
    the action without that question."""
    from dataclasses import replace

    from genesis.guardian import live_drop

    w = world
    lock = {"held": False}

    async def hold(_config, diagnosis):
        if not lock["held"]:
            return diagnosis
        return replace(
            diagnosis, recommended_action=RecoveryAction.ESCALATE,
            escalation=live_drop.WAITING_ON_LOCK,
        )

    async def execute(diagnosis, **_kw):
        if diagnosis.escalation in live_drop.WAITS:
            w.sm.mark_waiting()  # as RecoveryEngine._mark_wait does
        return ran_ok()

    w.engine.execute.side_effect = execute
    with patch("genesis.guardian.check.live_drop.hold_for_lock", hold):
        await _at_gate2(w)
        w.load()
        w.channel.tap("APPROVE")
        lock["held"] = True
        with patch.object(ConfirmationStateMachine, "persist", return_value=False):
            await w.tick()  # the end-of-check save still runs
        disk = w.on_disk()
        assert disk["open_gate"] is None and disk["waiting_on_update_lock"] is True
        lock["held"] = False
        await w.tick()  # the lock is free
    ran = [c.args[0].recommended_action for c in w.engine.execute.await_args_list]
    assert RecoveryAction.RESTART_SERVICES not in ran


async def test_6007_a_failed_save_after_a_failed_diagnosis_keeps_the_question_on_disk(
    world: World,
):
    w = world
    await w.tick()
    disk = w.on_disk()
    assert disk["down_alert_sent"] is True
    disk["open_gate"]["stage"] = "diagnosing"
    w.path.write_text(json.dumps(disk))
    w.diagnose.side_effect = RuntimeError("diagnosis broke")
    with patch.object(ConfirmationStateMachine, "persist", return_value=False):
        await w.tick()  # the end-of-check save still runs
    disk = w.on_disk()
    assert disk["open_gate"]["stage"] == "diagnosing" and disk["down_alert_sent"] is True
    w.diagnose.side_effect = None
    await w.tick()  # the diagnosis runs again; Gate 1 is not asked again
    assert w.on_disk()["open_gate"]["stage"] == "gate2"


async def test_6007_a_failed_save_of_answered_taps_leaves_them_unspent_on_disk(world: World):
    w = world
    _allow(w, "7")
    await w.tick()
    w.load()
    tap = w.channel.tap("APPROVE")  # from an unlisted user
    with patch.object(ConfirmationStateMachine, "persist", return_value=False):
        await w.tick()  # the end-of-check save still runs
    assert tap["update_id"] not in w.on_disk().get("handled_updates", [])
    assert w.channel.answers == []
    await w.tick()
    assert any("Not authorised" in t for _q, t in w.channel.answers)


@pytest.mark.parametrize("text", [
    check._gate1_text("health_api", "a cause"),
    check._gate2_text(_diag(), snapshot=False),
], ids=["gate1", "gate2"])
def test_6007_the_gate_prompts_lead_with_the_buttons_and_bound_the_typed_reply(text: str):
    plain = check._display_text(text)
    assert "or Deny. If the buttons do not show, reply APPROVE or DENY" in plain
    assert "(read only while Genesis's bot is down)" in plain
    assert "(or reply APPROVE or DENY" not in plain


async def test_6007_a_tap_on_a_superseded_nonce_is_answered_stale_and_acts_nothing(
    world: World,
):
    """Re-sent through a changed bot or chat, the question gets a new nonce: a
    tap carrying the old one never acts, whatever message it names."""
    w = world
    await w.tick()
    old = w.on_disk()["open_gate"]
    w.channel.dest_fingerprint = "another-dest"
    await w.tick()
    new = w.on_disk()["open_gate"]
    w.load()
    w.channel.tap("APPROVE", nonce=old["nonce"], message_id=new["message_id"], query_id="old")
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate1" and w.diagnose.await_count == 1
    assert any(q == "old" and "newest" in t.lower() for q, t in w.channel.answers)


async def test_6007_a_changed_destination_rotates_the_nonce_even_before_an_id_is_saved(
    tmp_path: Path,
):
    """The first send was delivered but its id never came back; the bot or chat
    then changed. The question goes out again with a new nonce, so a tap on the
    message sent through the old destination never acts."""
    w = World(tmp_path)
    w.channel = FakeGateChannel(lost_ids_at=(0,))
    await w.tick()
    old = w.on_disk()["open_gate"]
    assert old["message_id"] is None
    w.channel.dest_fingerprint = "another-dest"
    await w.tick()
    new = w.on_disk()["open_gate"]
    assert new["nonce"] != old["nonce"] and old["nonce"] in new["stale_nonces"]
    assert w.channel.sends[1][1] == new["nonce"]
    w.load()
    w.channel.tap("APPROVE", nonce=old["nonce"], message_id=w.channel.sends[0][2], query_id="old")
    await w.tick()
    assert w.on_disk()["open_gate"]["stage"] == "gate1" and w.diagnose.await_count == 1
