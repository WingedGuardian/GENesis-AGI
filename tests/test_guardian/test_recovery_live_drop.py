"""The Guardian runs an approved drop of the newest `live` candidate (#2978).

With ``recovery.live_engine`` on, an approved REVERT_CODE on `live` is ONE call
to the engine's guarded drop (`drop <branch> --expect-branch live --expect-head
<tip> --expect-candidate <pinned> --expect-leaving <json> --restart-server --wait
0`), which drops,
confirms and queues the restart under one update.lock hold. The Guardian only
judges the outcome: the action succeeds when genesis-server booted from
`live`'s new tip (scripts/lib/serving_commit.py, as deploy_code_only.sh status
reads it), with no 30 s probe. Every exit code has a row here. Off (the
default), recovery refuses REVERT_CODE on `live` as before. The container is a
fake that answers each command the Guardian sends by what it contains."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shlex
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.guardian.alert.dispatcher import AlertDispatcher
from genesis.guardian.config import GuardianConfig
from genesis.guardian.diagnosis import DiagnosisResult, RecoveryAction
from genesis.guardian.recovery import _DROP_TIMEOUT_S, RecoveryEngine
from genesis.guardian.snapshots import SnapshotManager
from genesis.guardian.state_machine import ConfirmationStateMachine, GuardianState

TIP = "a" * 40
NEW_TIP = "c" * 40
HEAD_A, HEAD_B = "1" * 40, "2" * 40
PIN_A, PIN_B = "3" * 40, "4" * 40
TARGET = ("feat/b", PIN_B, HEAD_B, TIP, ())


def _view(listed, holds, tip, checkout_head=None) -> dict:
    return {
        "version": 1,
        "manifest": {"state": "ok", "reason": None},
        "base": "b" * 40,
        "listed": [{"branch": b, "head": h, "in_checkout": True} for b, h in listed],
        "live": {"tip": tip, "holds": [{"branch": b, "head": h} for b, h in holds], "reason": None},
        "checkout": {"branch_ref": "refs/heads/live", "head": checkout_head or tip},
        "move_refusals": [],
    }


BEFORE = _view(
    (("feat/a", PIN_A), ("feat/b", PIN_B)), (("feat/a", HEAD_A), ("feat/b", HEAD_B)), TIP
)
AFTER = _view((("feat/a", PIN_A),), (("feat/a", HEAD_A),), NEW_TIP)
#: The manifest saved without feat/b, `live` not moved: a half-done drop.
HALF = _view((("feat/a", PIN_A),), (("feat/a", HEAD_A), ("feat/b", HEAD_B)), TIP)


def _boot(boot: str, live: str = NEW_TIP, state: str = "active", after: str = "x") -> str:
    return (
        f"a login banner\nActiveState={state}\nSubState=running\nInvocationID=x\nResult=success\n"
        f"live={live}\nboot={boot}\nafter={after}"
    )


#: genesis-server as it was before the drop: booted from `live`'s old tip.
OLD = _boot(TIP, TIP)
#: booted from `live`'s new tip: the drop took.
NEW = _boot(NEW_TIP)


class Box:
    """Answers the Guardian's commands. ``boots``: the successive answers of
    the server-boot probe (the last repeats) until the Guardian itself restarts
    genesis-server; ``after_restart`` from then on."""

    def __init__(self, drop=(0, "", ""), boots=(OLD, NEW), views=(AFTER,), after_restart=NEW):
        self.drop, self.after_restart = drop, after_restart
        self.boots, self.views = list(boots), list(views)
        self.calls: list[str] = []
        self.drop_timeout: float | None = None
        self.restarts = 0  # the Guardian's own starts and restarts

    async def __call__(self, *args, timeout=10.0, **kwargs):
        cmd = args[-1] if args[1:2] == ("exec",) else " ".join(args)
        self.calls.append(cmd)
        if "deploy_candidates drop" in cmd:
            self.drop_timeout = timeout
            return self.drop
        if "list --json --move-refusals" in cmd:
            view = self.views.pop(0) if len(self.views) > 1 else self.views[0]
            return (1, "", "") if view is None else (0, "a banner\n" + json.dumps(view), "")
        if "serving_commit.py" in cmd:
            if self.restarts:
                answer = self.after_restart
            else:
                answer = self.boots.pop(0) if len(self.boots) > 1 else self.boots[0]
            return (0, answer, "") if isinstance(answer, str) else answer
        if "--no-block genesis-server" in cmd:
            self.restarts += 1
            return (0, "", "")
        if "systemctl --user show genesis-server" in cmd:
            return (0, f"ActiveState=active\nSubState=running\nInvocationID=i{self.restarts}", "")
        if "symbolic-ref" in cmd:
            return (0, "refs/heads/live\n", "")
        if "live_checkout.py" in cmd:
            return (0, "live\n", "")
        return (0, "", "")  # journalctl

    @property
    def dropped(self) -> list[str]:
        return [c for c in self.calls if "deploy_candidates drop" in c]


def _engine(armed: bool = True) -> RecoveryEngine:
    config = GuardianConfig()
    config.recovery.live_engine = armed
    d = AlertDispatcher()
    ch = AsyncMock()
    ch.send.return_value = True
    d.add_channel(ch)
    return RecoveryEngine(config, ConfirmationStateMachine(config), SnapshotManager(config), d)


@pytest.fixture(autouse=True)
def _no_sleep():
    with patch("asyncio.sleep", new_callable=AsyncMock):
        yield


def _patched(box):
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(patch("genesis.guardian.recovery._run_subprocess", box))
    stack.enter_context(patch("genesis.guardian.live_drop._run_subprocess", box))
    return stack


async def _drop(box, engine=None, target=TARGET):
    engine = engine or _engine()
    engine._mark_drop_attempt(target)  # execute() records it before the call (#5007)
    with _patched(box):
        ok, detail = await engine._drop_candidate("genesis", *target)
    return ok, detail, engine


def _attempt_set(engine) -> bool:
    rec = engine._sm.state.live_drop_attempt
    return rec is not None and rec["branch"] == "feat/b" and rec["pinned_head"] == PIN_B


# ── the call ─────────────────────────────────────────────────────────────────


async def test_the_drop_is_one_call_to_the_engines_guarded_form():
    box = Box()
    await _drop(box)
    assert box.dropped == [
        "cd ~/genesis && scripts/deploy_candidates drop feat/b --expect-branch live "
        f"--expect-head {TIP} --expect-candidate {PIN_B} --expect-leaving '[]' "
        "--restart-server --wait 0"
    ]
    assert box.drop_timeout == _DROP_TIMEOUT_S == 120.0


async def test_the_drop_passes_the_leaving_set_gate_2_showed():
    """The engine refuses, nothing changed, when its plan takes out another set."""
    box = Box()
    await _drop(box, target=(*TARGET[:4], ("feat/a", "feat/it's")))
    assert "--expect-leaving " + shlex.quote(json.dumps(["feat/a", "feat/it's"])) in box.dropped[0]


async def test_a_branch_name_reaches_the_shell_quoted():
    box = Box()
    await _drop(box, target=("feat/it's", PIN_B, HEAD_B, TIP, ()))
    assert f"drop {shlex.quote(chr(39).join(['feat/it', 's']))} --expect-branch" in box.dropped[0]


async def test_note_lines_are_kept_three_and_counted():
    out = "\n".join(f"  NOTE: feat/x{i} left `live` with it" for i in range(5))
    ok, detail, _ = await _drop(Box(drop=(0, out, "")))
    assert ok and detail.count("NOTE:") == 3 and "and 2 more NOTE line(s)" in detail


# ── exit 0 ───────────────────────────────────────────────────────────────────


async def test_exit_0_succeeds_when_the_server_booted_from_the_new_tip():
    box = Box(drop=(0, "  genesis-server: restart queued.", ""))
    ok, detail, engine = await _drop(box)
    assert ok, detail
    assert "dropped feat/b" in detail and NEW_TIP[:12] in detail
    assert box.restarts == 0  # the engine queued it


async def test_exit_0_without_a_boot_from_the_new_tip_fails_and_records_the_attempt():
    box = Box(boots=(OLD,))
    ok, detail, engine = await _drop(box)
    assert not ok and "has not booted from `live`'s new tip" in detail
    assert box.restarts == 0 and _attempt_set(engine)


async def test_a_restart_during_the_boot_probe_is_not_a_boot_from_the_new_tip():
    """Round 3: a restart between the probe reads pairs the state of one run
    with the boot of the next, so a changed InvocationID reads as unknown."""
    box = Box(boots=(OLD, _boot(NEW_TIP, after="y")))
    ok, detail, engine = await _drop(box)
    assert not ok and "restarted during the probe" in detail
    assert _attempt_set(engine)


async def test_exit_0_with_an_unknown_boot_commit_is_not_success():
    box = Box(boots=(OLD, _boot("unknown: HEAD moved in the same second the server booted")))
    ok, detail, _ = await _drop(box)
    assert not ok and "same second" in detail


async def test_exit_0_a_crash_loop_on_the_old_tree_is_not_success():
    """A new invocation alone proves nothing (Restart=on-failure changes it):
    the boot commit must be `live`'s new tip."""
    box = Box(boots=(OLD, _boot(TIP, NEW_TIP)))
    ok, _, _ = await _drop(box)
    assert not ok


async def test_an_approved_drop_skips_the_30s_probe_and_leaves_health_to_the_next_check():
    engine = _engine()
    diagnosis = DiagnosisResult(
        likely_cause="crash loop",
        confidence_pct=80,
        evidence=[],
        recommended_action=RecoveryAction.REVERT_CODE,
        drop_candidate=TARGET,
    )
    probes = AsyncMock()
    with _patched(Box()), patch("genesis.guardian.recovery.collect_all_signals", probes):
        result = await engine.execute(diagnosis)
    assert result.success and "dropped feat/b" in result.detail
    probes.assert_not_awaited()
    assert engine._sm.current_state == GuardianState.RECOVERED


def _drop_diagnosis(action=RecoveryAction.REVERT_CODE) -> DiagnosisResult:
    return DiagnosisResult(
        likely_cause="crash loop",
        confidence_pct=80,
        evidence=[],
        recommended_action=action,
        drop_candidate=TARGET,
    )


@pytest.mark.parametrize(
    "drop,state",
    [
        ((-1, "", "timeout"), GuardianState.RECOVERED),  # an attempt is recorded
        ((1, "", "ERROR: x\nThe manifest change WAS saved"), GuardianState.RECOVERED),
    ],  # exit 200 is a lock wait (B2): test_drop_exit_200_and_the_deploy_marker_are_waits…
)
async def test_an_action_that_ran_after_a_drop_attempt_ends_in_recovered(drop, state):
    """Round-2 premise check, class A: RECOVERED's one transition to
    CONFIRMED_DEAD is what reopens the next diagnosis past the latch."""
    engine = _engine()
    sent = AsyncMock()
    with _patched(Box(drop=drop, views=(HALF,))), patch.object(engine._dispatcher, "send", sent):
        result = await engine.execute(_drop_diagnosis())
    assert not result.success and engine._sm.current_state == state
    assert sent.await_args.args[0].title == "Recovery failed: REVERT_CODE"  # alerts unchanged


async def test_a_restart_after_a_drop_attempt_that_leaves_genesis_down_is_judged_again():
    """The RESTART_SERVICES the proposal offers after a drop can boot the new tip
    and fail its probes: it must reach the next diagnosis too."""
    engine = _engine()
    engine._sm.state.live_drop_attempt = {"branch": "feat/b", "pinned_head": PIN_B, "tip": TIP, "at": "t"}
    probes = AsyncMock(return_value=MagicMock(all_alive=False, failed_signals=[]))
    with _patched(Box()), patch("genesis.guardian.recovery.collect_all_signals", probes):
        result = await engine.execute(_drop_diagnosis(RecoveryAction.RESTART_SERVICES))
    assert not result.success and engine._sm.current_state == GuardianState.RECOVERED


async def test_a_deferred_action_says_so_in_its_result():
    engine = _engine()
    engine._sm.record_recovery_attempt("RESTART_SERVICES")
    result = await engine.execute(_drop_diagnosis(RecoveryAction.RESTART_SERVICES))
    assert result.deferred and "backoff" in result.detail and "remaining" in result.detail


async def test_empty_tip_and_boot_reads_are_not_a_boot_from_the_new_tip():
    """A failed `live` read on a stopped unit gives two empty strings."""
    unread = _boot("unknown: x", live="", state="failed")
    ok, detail, _ = await _drop(Box(boots=(unread,)))
    assert not ok and "has not booted" in detail


# ── exit 4 and 5 ─────────────────────────────────────────────────────────────


async def test_exit_4_restarts_once_in_the_same_action():
    box = Box(drop=(4, "", "ERROR: the drop is done and confirmed, but ... exited 1"), boots=(OLD,))
    ok, detail, _ = await _drop(box)
    assert ok, detail
    assert box.restarts == 1


async def test_exit_5_with_the_new_boot_seen_restarts_nothing():
    ok, _, _ = await _drop(Box(drop=(5, "", "ERROR: ... got no answer")))
    assert ok


async def test_exit_5_with_the_old_server_still_running_restarts_once():
    box = Box(drop=(5, "", "ERROR: ... got no answer"), boots=(OLD, _boot(TIP)))
    ok, detail, _ = await _drop(box)
    assert ok, detail
    assert box.restarts == 1


async def test_exit_5_while_the_unit_is_activating_restarts_nothing():
    box = Box(drop=(5, "", ""), boots=(OLD, _boot("unknown: x", state="activating")))
    ok, detail, engine = await _drop(box)
    assert not ok and box.restarts == 0
    assert "restart outcome unknown" in detail and _attempt_set(engine)


async def test_exit_5_with_an_unknown_boot_commit_restarts_nothing():
    box = Box(drop=(5, "", ""), boots=(OLD, _boot("unknown: the reflog is empty")))
    ok, detail, _ = await _drop(box)
    assert not ok and box.restarts == 0 and "restart outcome unknown" in detail


async def test_exit_5_with_an_unreadable_unit_restarts_nothing():
    box = Box(drop=(5, "", ""), boots=(OLD, (1, "", "")))
    ok, _, _ = await _drop(box)
    assert not ok and box.restarts == 0


# ── exit 1 ───────────────────────────────────────────────────────────────────


async def test_exit_1_refused_changes_nothing_and_records_no_attempt():
    err = f"ERROR: the manifest pins feat/b at {'5' * 12}, not {PIN_B[:12]} (--expect-candidate): it changed since that was read; nothing changed."
    box = Box(drop=(1, "", err), views=(BEFORE,))
    ok, detail, engine = await _drop(box)
    assert not ok and "it changed since that was read" in detail
    assert box.restarts == 0 and engine._sm.state.live_drop_attempt is None


async def test_exit_1_after_the_save_with_the_drop_done_restarts_once():
    """The engine's still_in=False text: the drop is done, the restart missing."""
    err = (
        "ERROR: the drop of feat/b could not be confirmed: x. The manifest change WAS saved "
        "(feat/b is no longer a candidate) and the restart was not queued: the drop itself is "
        "done (feat/b is out of `live`); fix the above, then take the restart step printed above."
    )
    box = Box(drop=(1, "", err), boots=(OLD,))
    ok, detail, _ = await _drop(box)
    assert ok, detail
    assert box.restarts == 1


async def test_exit_1_after_the_save_half_done_restarts_nothing_and_names_rebuild():
    err = "ERROR: x\nThe manifest change WAS saved (feat/b is no longer a candidate), but `live` still runs it: fix the above, then run scripts/deploy_candidates rebuild."
    box = Box(drop=(1, "", err), views=(HALF,))
    ok, detail, engine = await _drop(box)
    assert not ok and box.restarts == 0
    assert "deploy_candidates rebuild" in detail and _attempt_set(engine)


async def test_exit_1_after_the_save_with_an_unreadable_view_restarts_nothing():
    err = "ERROR: the drop of feat/b could not be confirmed: y. The manifest change WAS saved"
    box = Box(drop=(1, "", err), views=(None,))
    ok, _, engine = await _drop(box)
    assert not ok and box.restarts == 0 and _attempt_set(engine)


async def test_exit_1_while_a_deploy_holds_the_marker_is_a_wait_not_a_fault():
    err = "ERROR: a live deploy (pid 5) holds the deploy marker /x — a dashboard update or a restore is running. Nothing changed."
    ok, detail, engine = await _drop(Box(drop=(1, "", err), views=(BEFORE,)))
    assert not ok and "a deploy is running" in detail
    assert engine._sm.state.live_drop_attempt is None


@pytest.mark.parametrize(
    "view",
    [
        None,  # unreadable
        HALF,  # the manifest changed
        _view(
            (("feat/a", PIN_A), ("feat/b", PIN_B)),
            (("feat/a", HEAD_A), ("feat/b", HEAD_B)),
            TIP,
            checkout_head="d" * 40,
        ),  # mid-move
    ],
)
async def test_an_exit_1_without_a_named_outcome_is_not_called_nothing_changed(view):
    """An incus failure or an unexpected engine error also exits 1: "nothing
    changed" needs a fresh view showing the pin, `live` and the checkout as they were."""
    box = Box(drop=(1, "", "Error: websocket: close 1006"), views=(view,))
    ok, detail, engine = await _drop(box)
    assert not ok and "nothing changed" not in detail
    assert box.restarts == 0 and _attempt_set(engine)


@pytest.mark.parametrize(
    "said",
    [
        "ERROR: the checkout is on main, not live at the expected commit; nothing changed.",
        "ERROR: files are in the way. Nothing changed.",
        "ERROR: x\nThe manifest is unchanged: this drop wrote nothing and `live` did not move.",
    ],
)
async def test_the_engines_own_refusal_records_no_attempt_on_an_unsettled_checkout(said):
    """A checkout off `live` is why the engine refused: an attempt recorded here
    would hold every later proposal at "may still be running"."""
    off_live = {**BEFORE, "checkout": {"branch_ref": "refs/heads/main", "head": "d" * 40}}
    box = Box(drop=(1, "", said), views=(off_live,))
    ok, detail, engine = await _drop(box)
    assert not ok and "was refused, nothing changed" in detail
    assert box.restarts == 0 and engine._sm.state.live_drop_attempt is None


async def test_exit_1_after_the_save_with_a_remaining_refusal_restarts_nothing():
    err = "ERROR: the drop of feat/b could not be confirmed: x. The manifest change WAS saved"
    view = {**AFTER, "move_refusals": ["the tree has uncommitted changes"]}
    box = Box(drop=(1, "", err), boots=(OLD,), views=(view,))
    ok, _, engine = await _drop(box)
    assert not ok and box.restarts == 0 and _attempt_set(engine)


# ── the other codes ──────────────────────────────────────────────────────────


async def test_exit_2_is_a_guardian_bug(caplog):
    with caplog.at_level(logging.ERROR):
        ok, detail, engine = await _drop(Box(drop=(2, "", "usage: ...")))
    assert not ok and "Guardian bug" in detail and "usage" in caplog.text
    assert engine._sm.state.live_drop_attempt is None


async def test_exit_97_is_the_test_fence():
    ok, detail, _ = await _drop(Box(drop=(97, "", "fence")))
    assert not ok and "test fence" in detail


async def test_exit_200_did_nothing():
    ok, detail, engine = await _drop(Box(drop=(200, "", "")))
    assert not ok and "update.lock is held" in detail and "nothing was done" in detail
    assert engine._sm.state.live_drop_attempt is None


@pytest.mark.parametrize("rc", [130, 143])
async def test_a_killed_drop_records_the_attempt_and_restarts_nothing(rc):
    box = Box(drop=(rc, "", ""), views=(HALF,))
    ok, detail, engine = await _drop(box)
    assert not ok and box.restarts == 0 and _attempt_set(engine)
    assert "deploy_candidates rebuild" in detail


async def test_a_client_timeout_records_the_attempt_and_restarts_nothing():
    box = Box(drop=(-1, "", "timeout"))
    ok, detail, engine = await _drop(box)
    assert not ok and "outcome was not seen" in detail
    assert box.restarts == 0 and _attempt_set(engine) and len(box.dropped) == 1


@pytest.mark.parametrize(
    "drop", [(126, "", ""), (127, "", ""), (255, "", ""), (-1, "", "No such file")]
)
async def test_an_unknown_exit_is_judged_like_a_timeout(drop):
    box = Box(drop=drop)
    ok, detail, engine = await _drop(box)
    assert not ok and "outcome was not seen" in detail
    assert box.restarts == 0 and _attempt_set(engine)


# ── off (the default): main's behaviour ──────────────────────────────────────


async def test_flag_off_recovery_refuses_revert_code_on_live_even_with_a_candidate():
    engine = _engine(armed=False)
    diagnosis = replace(
        DiagnosisResult(
            likely_cause="x",
            confidence_pct=80,
            evidence=[],
            recommended_action=RecoveryAction.REVERT_CODE,
        ),
        drop_candidate=TARGET,
    )
    box = Box()
    with _patched(box):
        ok, detail = await engine._execute_action(RecoveryAction.REVERT_CODE, diagnosis)
    assert not ok and detail.startswith("REVERT_CODE refused: the container checkout is on `live`")
    assert "ends lock holders" in detail  # main's text, unchanged
    assert not box.dropped


async def test_a_half_done_drop_escalation_names_the_rebuild():
    engine = _engine()
    diagnosis = DiagnosisResult(
        likely_cause="`live` still runs feat/b",
        confidence_pct=80,
        evidence=[],
        recommended_action=RecoveryAction.ESCALATE,
        escalation="half_done_drop",
    )
    sent = AsyncMock()
    with patch.object(engine._dispatcher, "send", sent):
        result = await engine.execute(diagnosis)
    alert = sent.await_args.args[0]
    assert result.success and "a drop did not finish" in alert.title
    assert "deploy_candidates rebuild" in alert.body


# ── #5007: the outcome-unknown end state is on disk before the engine call ───


def _on_disk(path) -> dict:
    return json.loads(path.read_text())


def _loaded_engine(tmp_path, prior=None) -> tuple[RecoveryEngine, object]:
    engine = _engine()
    path = tmp_path / "state.json"
    engine._sm.load_state(path)
    engine._sm.state.current_state = GuardianState.CONFIRMED_DEAD
    engine._sm.state.live_drop_attempt = prior
    return engine, path


class _Cancelled(Box):
    """The tick is cancelled (a SIGTERM) while the engine call runs."""

    async def __call__(self, *args, timeout=10.0, **kwargs):
        if "deploy_candidates drop" in (args[-1] if args else ""):
            raise asyncio.CancelledError
        return await super().__call__(*args, timeout=timeout, **kwargs)


async def test_a_drop_cancelled_mid_call_leaves_the_attempt_on_disk(tmp_path):
    engine, path = _loaded_engine(tmp_path)
    with _patched(_Cancelled()), pytest.raises(asyncio.CancelledError):
        await engine.execute(_drop_diagnosis())
    saved = _on_disk(path)
    assert saved["current_state"] == "recovered" and saved["recovery_attempts"] == 1
    assert saved["live_drop_attempt"]["branch"] == "feat/b"
    assert saved["live_drop_attempt"]["pinned_head"] == PIN_B
    # The next tick (a fresh process) holds through the backoff, then decides.
    sm = ConfirmationStateMachine(engine._config)
    sm.load_state(path)
    dead = MagicMock(all_alive=False, failed_signals=[], pause_state=MagicMock(paused=False))
    assert sm.process(dead).new_state == GuardianState.RECOVERED  # 100 s of backoff
    sm.state.last_recovery_at = "2000-01-01T00:00:00+00:00"
    t = sm.process(dead)
    assert t.new_state == GuardianState.CONFIRMED_DEAD and t.action_needed


async def test_any_action_cancelled_mid_call_leaves_a_counted_recovered_on_disk(tmp_path):
    engine, path = _loaded_engine(tmp_path)

    async def cancelled(*_a):
        raise asyncio.CancelledError

    with (
        _patched(Box()),  # update.lock reads free
        patch.object(engine, "_execute_action", cancelled),
        pytest.raises(asyncio.CancelledError),
    ):
        await engine.execute(_drop_diagnosis(RecoveryAction.RESTART_SERVICES))
    saved = _on_disk(path)
    assert saved["current_state"] == "recovered" and saved["recovery_attempts"] == 1
    assert saved["live_drop_attempt"] is None


_PRIOR = {"branch": "feat/c", "pinned_head": "9" * 40, "tip": "8" * 40, "at": "2026-11-20T09:00:00+00:00"}


@pytest.mark.parametrize("prior", [None, _PRIOR])
@pytest.mark.parametrize(
    "drop", [(1, "", "ERROR: x; nothing changed."), (1, "", "Error: websocket")]
)  # exit 200 is a lock wait (B2), with its own test
async def test_a_clean_refusal_restores_the_prior_attempt_on_disk(tmp_path, prior, drop):
    """The third row is refused by the engine's view (unchanged), not its words."""
    engine, path = _loaded_engine(tmp_path, prior)
    with _patched(Box(drop=drop, views=(BEFORE,))):
        result = await engine.execute(_drop_diagnosis())
    assert not result.success and "nothing" in result.detail
    assert engine._sm.state.live_drop_attempt == prior
    assert _on_disk(path)["live_drop_attempt"] == prior
    # Today's latch rule: a prior attempt still holds RECOVERED, none does not.
    want = GuardianState.RECOVERED if prior else GuardianState.CONFIRMED_DEAD
    assert engine._sm.current_state == want


async def test_the_backoff_runs_from_the_actions_end_counted_once():
    engine = _engine()

    async def slow(*_a):  # the attempt was counted long before the action ended
        engine._sm.state.last_recovery_at = "2000-01-01T00:00:00+00:00"
        return False, "x"

    with _patched(Box()), patch.object(engine, "_execute_action", slow):
        await engine.execute(_drop_diagnosis(RecoveryAction.RESTART_SERVICES))
    assert engine._sm.state.recovery_attempts == 1
    assert engine._sm.recovery_backoff_remaining_s("RESTART_SERVICES") > 95


async def test_a_checkpoint_that_cannot_be_saved_runs_nothing(tmp_path):
    """Round 1: no action starts without its outcome-unknown checkpoint on disk."""
    engine, path = _loaded_engine(tmp_path, _PRIOR)
    st = engine._sm.state
    st.recovery_attempts, st.last_recovery_at = 1, "2000-01-01T00:00:00+00:00"
    st.down_alert_sent = True
    before = {**st.to_dict(), "down_alert_sent": False}  # the next check re-decides
    action = AsyncMock(return_value=(True, "ran"))
    sent = AsyncMock()
    with (
        _patched(Box()),  # update.lock reads free (B2)
        patch.object(engine, "_execute_action", action),
        patch.object(engine._sm, "save_state", MagicMock(return_value=False)),
        patch.object(engine._dispatcher, "send", sent),
    ):
        result = await engine.execute(_drop_diagnosis())
    action.assert_not_awaited()
    assert not result.success and not result.deferred
    assert [a.args[0].severity.value for a in sent.await_args_list] == ["critical"]
    alert = sent.await_args.args[0]
    assert "could not save its state before REVERT_CODE; nothing was run" in alert.title + alert.body
    assert str(path) in alert.body and "next check" in alert.body
    assert engine._sm.state.to_dict() == before


# ── B2: update.lock on `live` (#4841 rework) ─────────────────────────────────

from genesis.guardian import cgroup_ops, live_drop  # noqa: E402


class LockBox(Box):
    """Box plus update.lock: ``lock`` the probe's successive exit codes (the
    last repeats), ``queue`` the exit of a restart queued under the lock (0:
    as Box), ``status`` what `incus info` reports, ``on_live`` the branch."""

    def __init__(self, lock=(0,), queue=0, status="Running", on_live=True, **kw):
        super().__init__(**kw)
        self.lock, self.queue, self.status, self.on_live = list(lock), queue, status, on_live

    async def __call__(self, *args, timeout=10.0, **kwargs):
        cmd = args[-1] if args[1:2] == ("exec",) else " ".join(args)
        if cmd == live_drop._LOCK_PROBE:
            self.calls.append(cmd)
            rc = self.lock.pop(0) if len(self.lock) > 1 else self.lock[0]
            return (rc, "a banner\ninode=77\npid=4242\n" if rc == 75 else "", "")
        if cmd.startswith("incus info"):
            self.calls.append(cmd)
            return (0, f"Name: genesis\nStatus: {self.status}\n", "")
        if "flock" in cmd and "--no-block genesis-server" in cmd and self.queue:
            self.calls.append(cmd)
            return (self.queue, "", "")
        if "symbolic-ref" in cmd and not self.on_live:
            self.calls.append(cmd)
            return (0, "refs/heads/main\n", "")
        if "live_checkout.py" in cmd and not self.on_live:
            self.calls.append(cmd)
            return (1, "other\n", "")
        return await super().__call__(*args, timeout=timeout, **kwargs)

    def sent(self, needle: str) -> list[str]:
        return [c for c in self.calls if needle in c]


@pytest.mark.parametrize(
    "rc,state", [(0, "free"), (75, "held"), (1, "unreadable"), (-1, "unreadable")]
)
async def test_the_lock_probe_maps_its_exit_code(rc, state):
    with _patched(LockBox(lock=(rc,))):
        got, who, inode = await live_drop.lock_state("genesis")
    assert got == state
    if state == "held":
        assert "4242" in who and inode == "77"


@pytest.mark.parametrize(
    "answer,stopped",
    [
        ((0, "Name: genesis\nStatus: STOPPED\n", ""), True),
        ((0, "Name: genesis\nStatus: Frozen\n", ""), False),
        ((0, "Name: genesis\nStatus: Running\n", ""), False),
        ((1, "Status: STOPPED\n", "error"), False),
        ((-1, "", "timeout"), False),
    ],
)
async def test_only_a_reported_stopped_counts(answer, stopped):
    with patch("genesis.guardian.live_drop._run_subprocess", AsyncMock(return_value=answer)):
        assert (await live_drop.container_status("genesis") == "stopped") is stopped


def _sh(
    cmd: str, home, *, login=True, unit_home=None, unit_rc=0, env_file=None,
    load="loaded", env_line=None, files_line=None, login_value=None, scan_max=None,
):
    """bash with a scratch HOME and a stub `systemctl` that reports the
    genesis-server unit's Environment (``unit_home``) or fails (``unit_rc``):
    never the real ~/.genesis. ``login``: GENESIS_HOME is set to ``home``."""
    import os
    import subprocess

    root = home.parent
    (root / "bin").mkdir(exist_ok=True)
    (root / "user").mkdir(exist_ok=True)
    stub = root / "bin" / "systemctl"
    # One `systemctl show` answers all three properties as Key=value lines.
    said = f"GENESIS_HOME={unit_home}" if unit_home else ""
    said = said if env_line is None else env_line
    files = f"{env_file} (ignore_errors=yes)" if env_file else ""
    files = files if files_line is None else files_line
    stub.write_text(
        "#!/bin/sh\ncase \"$*\" in\n"
        f"  *--value*LoadState*|*LoadState*--value*) echo '{load}';;\n"
        f"  *--value*EnvironmentFiles*|*EnvironmentFiles*--value*) echo '{files}';;\n"
        f"  *--value*) echo '{said}';;\n"
        "  *) cat <<'EOF'\n"
        f"LoadState={load}\nEnvironment={said}\nEnvironmentFiles={files}\nEOF\n"
        "  ;;\nesac\n"
        f"exit {unit_rc}\n"
    )
    stub.chmod(0o755)
    env = {**os.environ, "HOME": str(root / "user"), "PATH": f"{root / 'bin'}:{os.environ['PATH']}"}
    # The fd scan sees only this scratch tree: a deploy holding the real lock
    # (one may be running) never leaks into these tests.
    env["GENESIS_LOCK_SCAN_UNDER"] = str(root)
    if scan_max is not None:
        env["GENESIS_LOCK_SCAN_MAX"] = str(scan_max)
    env.pop("GENESIS_HOME", None)
    if login:
        env["GENESIS_HOME"] = str(home) if login_value is None else login_value
    return subprocess.run(["bash", "-c", cmd], env=env, capture_output=True, text=True, timeout=20)


def _end(holder) -> None:
    """Kill a lock holder's whole group: `flock path cmd` hands the lock fd to
    cmd, which would go on holding it as an orphan."""
    import contextlib
    import os
    import signal

    if holder.pid > 1:  # never killpg(1): every process of this user
        with contextlib.suppress(ProcessLookupError):
            os.killpg(holder.pid, signal.SIGKILL)
    holder.wait()


def test_the_probe_and_the_queued_restart_under_a_real_flock(tmp_path):
    """Real bash and flock on a scratch lock: free, held, no lock dir; the
    queued command inherits no lock fd and leaves the lock free on exit."""
    import subprocess
    import time

    from genesis.guardian.recovery import _UNDER_LOCK

    home = tmp_path / "gh"
    run = _UNDER_LOCK("sh -c 'ls -l /proc/$$/fd; echo ran'")
    assert _sh(live_drop._LOCK_PROBE, home).returncode == 0  # no lock dir: free
    assert not (home / "locks").exists()  # the probe made none
    r = _sh(run, home)
    assert r.returncode == 0 and "ran" in r.stdout
    (home / "locks").mkdir(parents=True)
    r = _sh(run, home)
    assert r.returncode == 0 and "ran" in r.stdout
    assert "update.lock" not in r.stdout  # -o: no inherited lock fd
    assert _sh(live_drop._LOCK_PROBE, home).returncode == 0  # free after exit
    holder = subprocess.Popen(
        ["flock", str(home / "locks" / "update.lock"), "sleep", "30"], start_new_session=True
    )
    try:
        deadline = time.monotonic() + 10
        while _sh(live_drop._LOCK_PROBE, home).returncode != 75:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        r = _sh(run, home)
        assert r.returncode == 75 and "ran" not in r.stdout
    finally:
        _end(holder)


_EVERY = [a for a in RecoveryAction if a != RecoveryAction.ESCALATE]


@pytest.mark.parametrize("lock", [75, 1])
@pytest.mark.parametrize("action", _EVERY)
async def test_c3_no_action_runs_while_update_lock_blocks(tmp_path, action, lock):
    """Nothing is counted, snapshotted or saved as RECOVERED; on disk the
    episode waits in CONFIRMED_DEAD, and the one message is the wait alert."""
    engine, path = _loaded_engine(tmp_path)
    ran, sent, take = AsyncMock(), AsyncMock(return_value=True), AsyncMock()
    with (
        _patched(LockBox(lock=(lock,))),
        patch.object(engine, "_execute_action", ran),
        patch.object(engine._dispatcher, "send", sent),
        patch.object(engine._snapshots, "take", take),
    ):
        result = await engine.execute(_drop_diagnosis(action))
    ran.assert_not_awaited()
    take.assert_not_awaited()
    assert result.waiting and not result.success and not result.deferred
    saved = _on_disk(path)
    assert saved["current_state"] == "confirmed_dead" and saved["waiting_on_update_lock"] is True
    assert saved["down_alert_sent"] is True  # the next ticks reach the wait tick
    assert saved["recovery_attempts"] == saved["io_triage_attempts"] == 0
    assert saved["last_recovery_at"] is None and saved["live_drop_attempt"] is None
    # Held: the one wait alert. Unreadable: none now; the next tick's first
    # message is the frozen APPROVE gate (owner ruling 91998f4f).
    assert [c.args[0].title for c in sent.await_args_list] == (
        ["Genesis down — waiting for a deploy to finish"] if lock == 75 else []
    )


async def test_c3_unreadable_with_the_container_stopped_runs_the_action():
    engine = _engine()
    ran = AsyncMock(return_value=(False, "x"))
    with _patched(LockBox(lock=(1,), status="STOPPED")), patch.object(engine, "_execute_action", ran):
        result = await engine.execute(_drop_diagnosis(RecoveryAction.RESTART_CONTAINER))
    ran.assert_awaited_once()
    assert not result.waiting


@pytest.mark.parametrize("armed,on_live", [(False, True), (True, False)])
async def test_c3_flag_off_or_off_live_changes_nothing(armed, on_live):
    engine = _engine(armed=armed)
    box = LockBox(lock=(75,), on_live=on_live)
    ran = AsyncMock(return_value=(False, "x"))
    with _patched(box), patch.object(engine, "_execute_action", ran):
        result = await engine.execute(_drop_diagnosis(RecoveryAction.RESTART_SERVICES))
    ran.assert_awaited_once()
    assert not result.waiting and not engine._sm.state.waiting_on_update_lock
    assert bool(box.sent("flock")) is armed  # off: the lock is never read


@pytest.mark.parametrize("lock,runs", [(1, True), (75, False)])
async def test_the_frozen_approval_runs_on_unreadable_and_refuses_held(lock, runs):
    engine = _engine()
    ran = AsyncMock(return_value=(True, "Container restarted"))
    probes = AsyncMock(return_value=MagicMock(all_alive=True))
    with (
        _patched(LockBox(lock=(lock,))),
        patch.object(engine, "_execute_action", ran),
        patch("genesis.guardian.recovery.collect_all_signals", probes),
    ):
        result = await engine.execute(
            _drop_diagnosis(RecoveryAction.RESTART_CONTAINER), owner_approved_unreadable=True
        )
    assert ran.await_count == int(runs) and result.waiting is not runs


async def test_a_lock_taken_during_the_snapshot_defers_and_restores_the_counters(tmp_path):
    engine, path = _loaded_engine(tmp_path)
    engine._sm.state.recovery_attempts = 1
    engine._sm.state.last_recovery_at = before = "2026-01-01T00:00:00+00:00"
    ran = AsyncMock()
    with (
        _patched(LockBox(lock=(0, 75))),
        patch.object(engine, "_execute_action", ran),
        patch.object(engine._snapshots, "safe_to_snapshot", AsyncMock(return_value=True)),
        patch.object(engine._snapshots, "take", AsyncMock(return_value="pre-recovery-1")),
    ):
        result = await engine.execute(_drop_diagnosis(RecoveryAction.RESTART_CONTAINER))
    ran.assert_not_awaited()
    saved = _on_disk(path)
    assert result.waiting and saved["recovery_attempts"] == 1
    assert saved["last_recovery_at"] == before and saved["current_state"] == "confirmed_dead"


# ── the restart queued under update.lock ─────────────────────────────────────

_RESTART = "systemctl --user restart --no-block genesis-server"


async def test_flag_off_the_restart_command_is_unchanged():
    box = LockBox()
    with _patched(box):
        await _engine(armed=False)._restart_services("genesis")
    assert box.sent("--no-block") == [_RESTART] and not box.sent("flock")


async def test_armed_the_restart_is_queued_under_update_lock():
    from genesis.guardian.recovery import _UNDER_LOCK

    box = LockBox()
    with _patched(box):
        ok, _ = await _engine()._restart_services("genesis")
    assert ok and box.sent("--no-block") == [_UNDER_LOCK(_RESTART)]


async def test_off_live_the_restart_is_mains_plain_command():
    """E: confirmed off `live`, the lock is never touched, even armed."""
    box = LockBox(queue=75, on_live=False)
    with _patched(box):
        ok, _ = await _engine()._restart_services("genesis")
    assert ok and box.sent("--no-block") == [_RESTART]


async def test_a_queue_whose_lock_lookup_fails_never_restarts():
    """A: the wrapper's exit 74 (lookup failed) holds the restart like 75."""
    from genesis.guardian.recovery import _Held

    box = LockBox(queue=74)
    with _patched(box):
        ok, detail = await _engine()._restart_services("genesis")
    assert not ok and isinstance(detail, _Held) and box.sent("--no-block")[-1] != _RESTART


async def test_a_held_queue_on_live_defers_with_no_attempt_and_no_failed_alert(tmp_path):
    engine, path = _loaded_engine(tmp_path)
    sent = AsyncMock(return_value=True)
    with _patched(LockBox(queue=75)), patch.object(engine._dispatcher, "send", sent):
        result = await engine.execute(_drop_diagnosis(RecoveryAction.RESTART_SERVICES))
    saved = _on_disk(path)
    assert result.waiting and saved["recovery_attempts"] == 0 and saved["last_recovery_at"] is None
    assert saved["current_state"] == "confirmed_dead" and saved["waiting_on_update_lock"] is True
    assert saved["down_alert_sent"] is True  # over the checkpoint's cleared latch (#5017)
    titles = [c.args[0].title for c in sent.await_args_list]
    assert titles[0] == "Attempting recovery: RESTART_SERVICES" and len(titles) == 2
    assert not any("Recovery failed" in t for t in titles)


@pytest.mark.parametrize("prior", [None, _PRIOR])
@pytest.mark.parametrize(
    "drop",
    [(200, "", ""), (1, "", "ERROR: a live deploy (pid 5) holds the deploy marker /x. Nothing changed.")],
)
async def test_drop_exit_200_and_the_deploy_marker_are_waits_that_cost_nothing(tmp_path, prior, drop):
    engine, path = _loaded_engine(tmp_path, prior)
    with _patched(LockBox(drop=drop, views=(BEFORE,))):
        result = await engine.execute(_drop_diagnosis())
    saved = _on_disk(path)
    assert result.waiting and saved["recovery_attempts"] == 0
    assert saved["live_drop_attempt"] == prior
    assert saved["current_state"] == "confirmed_dead"  # never RECOVERED: nothing ran


@pytest.mark.parametrize("action", [RecoveryAction.REVERT_CODE])
async def test_a_restart_held_after_work_ran_keeps_the_attempt(tmp_path, action):
    """A drop that changed `live` (exit 4: dropped, restart not queued) ran
    before the restart was held. (RESOURCE_CLEAR's cleanup now runs in the
    same exec as its queued restart: held, nothing ran; see below.)"""
    engine, path = _loaded_engine(tmp_path)
    old = "2000-01-01T00:00:00+00:00"

    async def sent_fn(alert, **_kw):
        if alert.title.startswith("Attempting"):  # the attempt began long ago
            engine._sm.state.last_recovery_at = old
        return True

    sent = AsyncMock(side_effect=sent_fn)
    with _patched(LockBox(drop=(4, "", ""), queue=75)), patch.object(engine._dispatcher, "send", sent):
        result = await engine.execute(_drop_diagnosis(action))
    saved = _on_disk(path)
    assert saved["last_recovery_at"] != old  # F: the backoff runs from the work's end
    body = sent.await_args.args[0].body  # SF1: the wait alert says what already ran
    assert "Nothing was restarted or dropped" not in body
    assert f"The approved {action.value} step ran; only the genesis-server restart is held" in body
    assert result.waiting and saved["recovery_attempts"] == 1
    assert saved["current_state"] == "confirmed_dead" and saved["waiting_on_update_lock"] is True
    if action == RecoveryAction.REVERT_CODE:
        assert saved["live_drop_attempt"]["branch"] == "feat/b"


# ── the host-side hint (measured: subtree pids, /proc/locks, cmdline) ────────


def _host(tmp_path, monkeypatch):
    cg, proc = tmp_path / "cg", tmp_path / "proc"
    (cg / "init.scope").mkdir(parents=True)
    (cg / "cgroup.procs").write_text("")  # the top level lists nothing (measured)
    (cg / "init.scope" / "cgroup.procs").write_text("100\n200\n")
    proc.mkdir()
    (proc / "locks").write_text(
        "1: FLOCK  ADVISORY  WRITE 200 00:2f:77 0 EOF\n"
        "2: FLOCK  ADVISORY  WRITE 999 00:2f:77 0 EOF\n"  # not in the container
        "3: -> FLOCK  ADVISORY  WRITE 100 00:2f:77 0 EOF\n"  # a waiter
        "4: FLOCK  ADVISORY  WRITE 100 00:2f:78 0 EOF\n"  # another file
    )
    (proc / "locks").write_text(
        (proc / "locks").read_text() + "5: FLOCK  ADVISORY  WRITE 250 00:2f:79 0 EOF\n"
    )  # 250 exited: its shell (300) still holds the fd
    (cg / "init.scope" / "cgroup.procs").write_text("100\n200\n300\n")
    for pid, comm, argv in (
        (200, "flock", b"flock\0-s\0update.lock\0sh\0-c\0TOKEN=s3cret scripts/update.sh\0"),
        (100, "python3", b"python3\0-m\0genesis\0"),
        (300, "bash", b"bash\0scripts/deploy_code_only.sh\0"),
    ):
        (proc / str(pid)).mkdir()
        (proc / str(pid) / "cmdline").write_bytes(argv)
        (proc / str(pid) / "comm").write_text(comm + "\n")
        (proc / str(pid) / "fd").mkdir()
    (proc / "300" / "fd" / "10").symlink_to("/srv/g/locks/update.lock")
    (proc / "100" / "fd" / "3").symlink_to("/srv/g/data/genesis.db")
    monkeypatch.setattr(cgroup_ops, "_cgroup_path", lambda _c: cg)
    monkeypatch.setattr(cgroup_ops, "_PROC", proc)


def test_the_host_names_the_update_lock_holder_by_inode(tmp_path, monkeypatch):
    _host(tmp_path, monkeypatch)
    """I: the process name and pid only, never argv."""
    assert cgroup_ops.lock_holders("genesis", "77") == [(200, "flock")]


@pytest.mark.parametrize("inode", ["79", "80", ""])
def test_with_no_live_lock_row_the_host_prefers_the_pids_holding_the_fd(
    tmp_path, monkeypatch, inode
):
    """The flock helper exited (79), the kernel hides the row entirely (80,
    measured for a normal deploy), or no inode is known: the processes whose
    fds point at update.lock are named, before any name match."""
    _host(tmp_path, monkeypatch)
    assert cgroup_ops.lock_holders("genesis", inode) == [(300, "bash")]


def test_with_no_fd_visible_the_host_falls_back_to_the_name_match(tmp_path, monkeypatch):
    _host(tmp_path, monkeypatch)
    (tmp_path / "proc" / "300" / "fd" / "10").unlink()
    assert cgroup_ops.lock_holders("genesis", "80") == [(200, "flock"), (300, "bash")]





async def test_the_host_hint_is_text_and_bounded(tmp_path, monkeypatch):
    import time

    _host(tmp_path, monkeypatch)
    hint = await live_drop.host_hint("genesis", "77")
    assert "pid 200 (flock)" in hint and "s3cret" not in hint
    monkeypatch.setattr(cgroup_ops, "lock_holders", lambda *_a: [])
    assert "none seen" in await live_drop.host_hint("genesis", "5")
    monkeypatch.setattr(cgroup_ops, "lock_holders", lambda *_a: time.sleep(1))
    monkeypatch.setattr(live_drop, "_HINT_TIMEOUT_S", 0.05)
    assert "cannot tell" in await live_drop.host_hint("genesis", "77")

    def broken(*_a):
        raise OSError("no")

    monkeypatch.setattr(cgroup_ops, "lock_holders", broken)
    assert "cannot tell" in await live_drop.host_hint("genesis", "77")


async def test_the_restored_state_is_on_disk_before_the_wait_alert(tmp_path):
    """NOTE 4: a tick killed while the alert is sent leaves the wait, not
    #5017's checkpoint (an attempt counted that never ran, the latch clear)."""
    engine, path = _loaded_engine(tmp_path)
    seen: list[dict] = []

    async def send(alert, **_kw):
        seen.append(_on_disk(path))
        return True

    with _patched(LockBox(queue=75)), patch.object(engine._dispatcher, "send", send):
        await engine.execute(_drop_diagnosis(RecoveryAction.RESTART_SERVICES))
    at_wait_alert = seen[-1]
    assert at_wait_alert["recovery_attempts"] == 0 and at_wait_alert["waiting_on_update_lock"]
    assert at_wait_alert["down_alert_sent"] is True


@pytest.mark.skipif(
    __import__("os").geteuid() == 0, reason="root searches a mode-000 dir: no failed lookup"
)
def test_an_unlookupable_lock_dir_is_unreadable_never_free(tmp_path):
    """A: only a confirmed-absent lock dir (ENOENT) reads free; a parent the
    user cannot search is a failed lookup: the probe says unreadable, and the
    queued command never runs without the lock."""
    from genesis.guardian.recovery import _UNDER_LOCK

    run = _UNDER_LOCK("echo ran")
    home = tmp_path / "gh"
    (home / "locks").mkdir(parents=True)
    home.chmod(0o000)
    try:
        assert _sh(live_drop._LOCK_PROBE, home).returncode not in (0, 75)
        r = _sh(run, home)
        assert r.returncode not in (0, 75) and "ran" not in r.stdout
    finally:
        home.chmod(0o755)
    absent = tmp_path / "absent"
    assert _sh(live_drop._LOCK_PROBE, absent).returncode == 0
    assert "ran" in _sh(run, absent).stdout


def test_the_lock_the_server_unit_names_is_read_too(tmp_path):
    """B: a relocated install whose GENESIS_HOME is set for genesis-server but
    not in the login shell: its lock is read, held there reads held; an
    unreadable unit Environment reads unreadable."""
    import subprocess
    import time

    from genesis.guardian.recovery import _UNDER_LOCK

    unit = tmp_path / "relocated"
    (unit / "locks").mkdir(parents=True)
    lock = str(unit / "locks" / "update.lock")
    login = tmp_path / "gh"
    holder = subprocess.Popen(["flock", lock, "sleep", "30"], start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while subprocess.run(["flock", "-n", lock, "true"]).returncode == 0:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert _sh(live_drop._LOCK_PROBE, login, login=False, unit_home=unit).returncode == 75
        r = _sh(_UNDER_LOCK("echo ran"), login, login=False, unit_home=unit)
        assert r.returncode == 75 and "ran" not in r.stdout
    finally:
        _end(holder)
    r = _sh(live_drop._LOCK_PROBE, login, unit_rc=1)  # 14abd7df: best effort
    assert r.returncode == 0 and "unchecked=1" in r.stdout


@pytest.mark.parametrize("action", [RecoveryAction.RESTART_CONTAINER, RecoveryAction.SNAPSHOT_ROLLBACK])
async def test_a_lock_taken_during_the_pre_recovery_alert_defers_without_a_snapshot(
    tmp_path, action
):
    """C: the lock is read again after the last await before the action."""
    engine, path = _loaded_engine(tmp_path)
    ran = AsyncMock()
    with (
        _patched(LockBox(lock=(0, 75))),
        patch.object(engine, "_execute_action", ran),
        patch.object(engine._snapshots, "safe_to_snapshot", AsyncMock(return_value=False)),
    ):
        result = await engine.execute(_drop_diagnosis(action))
    ran.assert_not_awaited()
    saved = _on_disk(path)
    assert result.waiting and saved["recovery_attempts"] == 0
    assert saved["current_state"] == "confirmed_dead"


async def test_a_plain_wait_alert_is_stamped_only_when_sent_or_queued():
    """H: neither sent nor queued leaves the stamp, so a later tick retries."""
    sm = ConfirmationStateMachine(GuardianConfig())
    sm.mark_waiting()
    d = MagicMock(send=AsyncMock(return_value=True), send_or_queue=AsyncMock(return_value=False))
    await live_drop.send_wait_alert(sm, d, "t", "b")
    assert sm.state.last_alert_at is None
    d.send_or_queue = AsyncMock(return_value=True)
    await live_drop.send_wait_alert(sm, d, "t", "b")
    assert sm.state.last_alert_at is not None


def test_the_lock_the_server_environment_file_names_is_read_too(tmp_path):
    """Review SF4: the shipped unit sets GENESIS_HOME through EnvironmentFile=."""
    import subprocess
    import time

    from genesis.guardian.recovery import _UNDER_LOCK

    unit = tmp_path / "relocated"
    (unit / "locks").mkdir(parents=True)
    lock = str(unit / "locks" / "update.lock")
    env_file = tmp_path / "server.env"
    env_file.write_text(f"# a comment\nOTHER=1\nGENESIS_HOME={unit}\n")
    login = tmp_path / "gh"
    holder = subprocess.Popen(["flock", lock, "sleep", "30"], start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while subprocess.run(["flock", "-n", lock, "true"]).returncode == 0:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert _sh(live_drop._LOCK_PROBE, login, login=False, env_file=env_file).returncode == 75
        r = _sh(_UNDER_LOCK("echo ran"), login, login=False, env_file=env_file)
        assert r.returncode == 75 and "ran" not in r.stdout
    finally:
        _end(holder)


@pytest.mark.skipif(  # c4701698325: root reads through a mode-000 dir
    __import__("os").geteuid() == 0, reason="root reads a mode-000 dir: no failed lookup"
)
def test_the_wrappers_unreadable_exit_is_74_not_a_command_code(tmp_path):
    """NOTE: 3 could be the command's own exit; 74 is reserved for the lookup."""
    home = tmp_path / "gh"
    env_file = tmp_path / "sealed" / "server.env"
    env_file.parent.mkdir()
    env_file.write_text("GENESIS_HOME=/x\n")
    env_file.parent.chmod(0o000)
    try:
        assert _sh(live_drop._LOCK_PROBE, home, env_file=env_file).returncode == 74
    finally:
        env_file.parent.chmod(0o755)


@pytest.mark.parametrize("rc", [66, 73, 74])
async def test_a_lock_that_cannot_be_opened_holds_the_restart(rc):
    """NOTE: flock's open failures and the lookup code are held, not failures."""
    from genesis.guardian.recovery import _Held

    box = LockBox(queue=rc)
    with _patched(box):
        ok, detail = await _engine()._restart_services("genesis")
    assert not ok and isinstance(detail, _Held)


# ── #5042 round 2 ────────────────────────────────────────────────────────────

_NOT_ROOT = pytest.mark.skipif(
    __import__("os").geteuid() == 0, reason="root reads a mode-000 dir: no failed lookup"
)


@_NOT_ROOT
def test_an_environment_file_behind_an_unsearchable_dir_is_unreadable(tmp_path):
    """c4699117656 / eb751244: a named file the probe cannot read (anything
    but ENOENT) reads unreadable; the wrapper never runs its command."""
    from genesis.guardian.recovery import _UNDER_LOCK

    env_file = tmp_path / "sealed" / "server.env"
    env_file.parent.mkdir()
    env_file.write_text("GENESIS_HOME=/somewhere\n")
    env_file.parent.chmod(0o000)
    try:
        home = tmp_path / "gh"
        assert _sh(live_drop._LOCK_PROBE, home, env_file=env_file).returncode == 74
        r = _sh(_UNDER_LOCK("echo ran"), home, env_file=env_file)
        assert r.returncode == 74 and "ran" not in r.stdout
    finally:
        env_file.parent.chmod(0o755)


def test_a_named_environment_file_that_does_not_exist_is_skipped(tmp_path):
    assert _sh(live_drop._LOCK_PROBE, tmp_path / "gh", env_file=tmp_path / "gone.env").returncode == 0


@pytest.mark.parametrize("load", ["not-found", "masked"])
def test_a_unit_systemd_reports_not_loaded_is_best_effort(tmp_path, load):
    """b5dff1b1: not loaded -> the default and login-shell paths only, marked."""
    r = _sh(live_drop._LOCK_PROBE, tmp_path / "gh", load=load, unit_home=tmp_path / "x")
    assert r.returncode == 0 and "unchecked=1" in r.stdout


@pytest.mark.parametrize(
    "kw",
    [
        {"env_line": '"GENESIS_HOME=/a b"'},  # systemd quotes a value with a space
        {"files_line": "/a b.env (ignore_errors=yes)"},  # a path it cannot split
    ],
)
def test_a_path_the_probe_cannot_parse_is_unreadable(tmp_path, kw):
    assert _sh(live_drop._LOCK_PROBE, tmp_path / "gh", **kw).returncode == 74


def test_a_quoted_home_with_a_space_in_an_environment_file_is_unreadable(tmp_path):
    env_file = tmp_path / "server.env"
    env_file.write_text('GENESIS_HOME="/a b"\n')
    assert _sh(live_drop._LOCK_PROBE, tmp_path / "gh", env_file=env_file).returncode == 74


def test_the_fd_scan_sees_a_held_update_lock_no_source_names(tmp_path):
    """b5dff1b1: a path-independent cross-check backs the resolver: an
    update.lock held at a path no GENESIS_HOME names still reads held, and the
    wrapper refuses."""
    import subprocess
    import time

    from genesis.guardian.recovery import _UNDER_LOCK

    elsewhere = tmp_path / "elsewhere" / "locks"
    elsewhere.mkdir(parents=True)
    lock = str(elsewhere / "update.lock")
    holder = subprocess.Popen(["flock", lock, "sleep", "30"], start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while subprocess.run(["flock", "-n", lock, "true"]).returncode == 0:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        home = tmp_path / "gh"
        assert _sh(live_drop._LOCK_PROBE, home).returncode == 75
        r = _sh(_UNDER_LOCK("echo ran"), home)
        assert r.returncode == 75 and "ran" not in r.stdout
    finally:
        _end(holder)
    assert _sh(live_drop._LOCK_PROBE, tmp_path / "gh").returncode == 0  # control


async def test_the_probe_names_the_holder_in_one_exec_and_notes_an_unchecked_unit():
    """P3: the holder comes from the resolved path the probe read, not a
    second login-shell read; an unread unit is said in the wait text."""

    class Unchecked(LockBox):
        async def __call__(self, *args, timeout=10.0, **kwargs):
            cmd = args[-1] if args[1:2] == ("exec",) else " ".join(args)
            if cmd == live_drop._LOCK_PROBE:
                self.calls.append(cmd)
                return (75, "unchecked=1\ninode=77\npid=4242\n", "")
            return await super().__call__(*args, timeout=timeout, **kwargs)

    box = Unchecked()
    with _patched(box):
        state, who, inode = await live_drop.lock_state("genesis")
    assert state == "held" and "4242" in who and inode == "77"
    assert "could not be checked" in who
    assert box.sent("live_drop") == [] and len(box.calls) == 1


async def test_a_host_that_cannot_read_the_cgroup_says_cannot_tell(tmp_path, monkeypatch):
    """P3: a failed read is never "none seen"."""
    monkeypatch.setattr(cgroup_ops, "_cgroup_path", lambda _c: tmp_path / "no-such-cgroup")
    hint = await live_drop.host_hint("genesis", "77")
    assert "cannot tell" in hint and "none seen" not in hint


def test_the_fd_scan_sees_a_lock_whose_flock_helper_exited(tmp_path):
    """MEASURED: a deploy takes update.lock with `flock FD` and the helper
    exits; /proc/locks and lslocks then list nothing. The shell's open fd is
    what shows it."""
    import subprocess
    import time

    from genesis.guardian.recovery import _UNDER_LOCK

    locks = tmp_path / "deploy" / "locks"
    locks.mkdir(parents=True)
    lock = locks / "update.lock"
    holder = subprocess.Popen(
        ["bash", "-c", f'exec 9>"{lock}"; flock -w 10 9 || exit 1; exec sleep 30'],
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10
        while subprocess.run(["flock", "-n", str(lock), "true"]).returncode == 0:
            assert holder.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        home = tmp_path / "gh"
        assert _sh(live_drop._LOCK_PROBE, home).returncode == 75
        r = _sh(_UNDER_LOCK("echo ran"), home)
        assert r.returncode == 75 and "ran" not in r.stdout
    finally:
        _end(holder)


# ── #5042 round-2 fix review ─────────────────────────────────────────────────


@pytest.mark.parametrize("spelling", ["slash", "symlink"])
def test_one_lock_named_two_ways_is_locked_once(tmp_path, spelling):
    """SF1: two spellings of one file are two open file descriptions, and the
    second flock would conflict with the first: a false HELD forever."""
    home = tmp_path / "gh"
    (home / "locks").mkdir(parents=True)
    if spelling == "slash":
        other = f"{home}/"
    else:
        (tmp_path / "alias").symlink_to(home)
        other = str(tmp_path / "alias")
    assert _sh(live_drop._LOCK_PROBE, home, unit_home=other).returncode == 0
    r = _sh(live_drop.under_lock("echo ran"), home, unit_home=other)
    assert r.returncode == 0 and "ran" in r.stdout


def test_one_lock_named_two_ways_still_reads_held(tmp_path):
    import subprocess
    import time

    home = tmp_path / "gh"
    (home / "locks").mkdir(parents=True)
    lock = str(home / "locks" / "update.lock")
    holder = subprocess.Popen(["flock", lock, "sleep", "30"], start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while subprocess.run(["flock", "-n", lock, "true"]).returncode == 0:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert _sh(live_drop._LOCK_PROBE, home, unit_home=f"{home}/").returncode == 75
    finally:
        _end(holder)


def test_a_cut_short_fd_scan_is_marked_never_complete(tmp_path):
    """SF2: the scan's bound must not read as a complete cross-check."""
    r = _sh(live_drop._LOCK_PROBE, tmp_path / "gh", scan_max=0)
    assert r.returncode == 0 and "partial=1" in r.stdout


async def test_a_partial_scan_is_said_in_the_wait_text():
    class Partial(LockBox):
        async def __call__(self, *args, timeout=10.0, **kwargs):
            cmd = args[-1] if args[1:2] == ("exec",) else " ".join(args)
            if cmd == live_drop._LOCK_PROBE:
                return (75, "partial=1\ninode=77\npid=4242\n", "")
            return await super().__call__(*args, timeout=timeout, **kwargs)

    with _patched(Partial()):
        _state, who, _inode = await live_drop.lock_state("genesis")
    assert "could not be checked" in who


def test_only_an_exact_genesis_home_token_counts(tmp_path):
    """NOTE: GENESIS_HOME_X= is another variable, not an unparseable home."""
    r = _sh(live_drop._LOCK_PROBE, tmp_path / "gh", env_line="GENESIS_HOME_X=/y OTHER=GENESIS_HOME")
    assert r.returncode == 0


def test_the_login_shell_home_goes_through_the_same_rule(tmp_path):
    """NOTE: a relative or quoted login value is unparseable, not resolved."""
    assert _sh(live_drop._LOCK_PROBE, tmp_path / "gh", login_value="relative/home").returncode == 74


def test_the_resolver_makes_one_systemctl_call_of_at_most_3_s():
    """NOTE: the restart shares the 30 s exec with the resolver."""
    assert live_drop._RESOLVER.count('"systemctl"') == 1
    assert "timeout=3" in live_drop._RESOLVER


# ── #5042 round 3: held wins over every failed lookup ───────────────────────


def _holding(lock):
    """A context that holds ``lock`` (flock) until it exits."""
    import contextlib
    import subprocess
    import time

    @contextlib.contextmanager
    def held():
        lock.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen(["flock", str(lock), "sleep", "30"], start_new_session=True)
        try:
            deadline = time.monotonic() + 10
            while subprocess.run(["flock", "-n", str(lock), "true"]).returncode == 0:
                assert time.monotonic() < deadline
                time.sleep(0.05)
            yield
        finally:
            _end(holder)

    return held()


def _sealed(path):
    """``path``'s parent made unsearchable; returns the undo."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o000)
    return lambda: path.parent.chmod(0o755)


def _failing(tmp_path, kind):
    """_sh keywords for one failed lookup of each kind, and the undo."""
    env = tmp_path / "server.env"
    if kind == "login":
        return {"login_value": "relative/home"}, None
    if kind == "unit_environment":
        return {"env_line": '"GENESIS_HOME=/a b"'}, None
    if kind == "unit_environment_files":
        return {"files_line": "/a b.env (ignore_errors=yes)"}, None
    if kind in ("file_value", "file_expansion"):
        env.write_text('GENESIS_HOME="/a b"\n' if kind == "file_value" else "GENESIS_HOME=$HOME/g\n")
        return {"env_file": env}, None
    if kind == "file_unreadable":
        sealed = tmp_path / "sealed" / "server.env"
        undo = _sealed(sealed)
        return {"env_file": sealed}, undo
    if kind == "lock_dir_unsearchable":
        return {"unit_home": tmp_path / "shut" / "gh"}, _sealed(tmp_path / "shut" / "gh")
    # lock_unopenable: the locks dir exists, update.lock cannot be created in it
    locks = tmp_path / "ro" / "locks"
    locks.mkdir(parents=True)
    locks.chmod(0o500)
    return {"unit_home": tmp_path / "ro"}, lambda: locks.chmod(0o755)


_ROOT_ONLY_PASSES = {"file_unreadable", "lock_dir_unsearchable", "lock_unopenable"}


@pytest.mark.parametrize(
    "kind",
    [
        "login", "unit_environment", "unit_environment_files", "file_value", "file_expansion",
        "file_unreadable", "lock_dir_unsearchable", "lock_unopenable",
    ],
)
def test_a_held_lock_reads_held_whatever_other_lookup_failed(tmp_path, kind):
    """c4701698302: a failed lookup never preempts a confirmed hold. The held
    lock is one only the fd scan finds (tested last), so every failure comes
    before it; without the holder the same failure reads unreadable (74)."""
    import os

    if kind in _ROOT_ONLY_PASSES and os.geteuid() == 0:
        pytest.skip("root bypasses the permission a failed lookup needs")
    kw, undo = _failing(tmp_path, kind)
    home = tmp_path / "gh"
    try:
        with _holding(tmp_path / "elsewhere" / "locks" / "update.lock"):
            r = _sh(live_drop._LOCK_PROBE, home, **kw)
            assert r.returncode == 75, r.stdout
            r = _sh(live_drop.under_lock("echo ran"), home, **kw)
            assert r.returncode == 75 and "ran" not in r.stdout
        r = _sh(live_drop.under_lock("echo ran"), home, **kw)
        assert r.returncode == 74 and "ran" not in r.stdout and "unreadable=" in r.stdout
    finally:
        if undo:
            undo()


@pytest.mark.parametrize(
    "line,rc",
    [
        ("GENESIS_HOME = {h}\n", 75),  # c4701698308: whitespace around the key
        ("  export GENESIS_HOME={h}\n", 75),
        ("GENESIS_HOME={h}\r\n", 75),  # CRLF
        ('GENESIS_HOME="{h}"   \n', 75),
        ("GENESIS_HOME='{h}'\n", 75),
        ("#GENESIS_HOME=/a b\n;GENESIS_HOME=/a b\nGENESIS_HOME={h}\n", 75),  # comments
        ("GENESIS_HOME_X={h}\n", 0),  # another variable
        ("GENESIS_HOME=$HOME/g\n", 74),  # expansion it cannot resolve safely
        ("GENESIS_HOME=${{X}}/g\n", 74),
    ],
)
def test_an_environment_file_genesis_home_is_parsed_as_systemd_reads_it(tmp_path, line, rc):
    """The fd scan is off (scan_max=0), so only the parsed path can show the hold."""
    unit = tmp_path / "relocated"
    env = tmp_path / "server.env"
    env.write_bytes(line.format(h=unit).encode())
    with _holding(unit / "locks" / "update.lock"):
        r = _sh(live_drop._LOCK_PROBE, tmp_path / "gh", env_file=env, scan_max=0)
    assert r.returncode == rc, r.stdout



@pytest.mark.parametrize("gone", [("cmdline",), ("cmdline", "comm")])
async def test_a_confirmed_holder_is_kept_when_its_process_cannot_be_read(
    tmp_path, monkeypatch, gone
):
    """c4701698276: a pid /proc/locks (200) or the fd scan (300) confirmed is
    named even when its cmdline, or its comm, cannot be read: never "none seen"."""
    _host(tmp_path, monkeypatch)
    for pid in ("200", "300"):
        for name in gone:
            (tmp_path / "proc" / pid / name).unlink()
    unknown = "comm" in gone
    assert cgroup_ops.lock_holders("genesis", "77") == [(200, "name unknown" if unknown else "flock")]
    assert cgroup_ops.lock_holders("genesis", "79") == [(300, "name unknown" if unknown else "bash")]
    hint = await live_drop.host_hint("genesis", "77")
    assert "pid 200" in hint and "none seen" not in hint


@pytest.mark.parametrize("lock", [75, 1])
async def test_io_triage_reads_the_lock_again_before_it_kills(monkeypatch, lock):
    """CodeRabbit outside-diff (recovery.py:574): a deploy that takes the lock
    during the I/O sample is likely the top consumer; it is never killed on a
    lock read from before the sample. The hold costs no attempt."""
    from genesis.guardian.recovery import _Held

    kill = AsyncMock(return_value=True)
    monkeypatch.setattr(
        cgroup_ops, "find_top_io_pids_rate",
        lambda *_a: [{"pid": 4242, "comm": "update.sh", "total_rate": 9e6}],
    )
    monkeypatch.setattr(cgroup_ops, "read_io_pressure", lambda *_a: None)
    monkeypatch.setattr(cgroup_ops, "kill_pid", kill)
    engine = _engine()
    with _patched(LockBox(lock=(lock,))):
        ok, detail = await engine._io_triage("genesis")
    kill.assert_not_awaited()
    assert not ok and isinstance(detail, _Held) and detail.clean
    with _patched(LockBox(lock=(0,))):
        ok, _detail = await engine._io_triage("genesis")
    kill.assert_awaited_once()  # control: a free lock kills as before


async def test_io_triage_held_at_the_kill_waits_with_no_attempt_counted(tmp_path, monkeypatch):
    engine, path = _loaded_engine(tmp_path)
    kill = AsyncMock(return_value=True)
    monkeypatch.setattr(
        cgroup_ops, "find_top_io_pids_rate",
        lambda *_a: [{"pid": 4242, "comm": "update.sh", "total_rate": 9e6}],
    )
    monkeypatch.setattr(cgroup_ops, "read_io_pressure", lambda *_a: None)
    monkeypatch.setattr(cgroup_ops, "kill_pid", kill)
    with (
        _patched(LockBox(lock=(0, 0, 75))),
        patch.object(engine._snapshots, "safe_to_snapshot", AsyncMock(return_value=False)),
    ):
        result = await engine.execute(_drop_diagnosis(RecoveryAction.IO_TRIAGE))
    kill.assert_not_awaited()
    saved = _on_disk(path)
    assert result.waiting and saved["io_triage_attempts"] == 0 and saved["waiting_on_update_lock"]


# ── #5058: update.lock held across the action, the approval re-read last ─────


def _holder(cmd: str):
    """live_drop's holder client, as a local shell answering ``cmd``."""

    async def spawn(*_args, **kw):
        return await asyncio.create_subprocess_exec("sh", "-c", cmd, **kw)

    return spawn


_HELD_BY_A_DEPLOY = "echo inode=77; echo pid=4242; exit 75"


def _rollback_snapshots(engine, *, restore=True, listed=("guardian-h",)):
    snaps = engine._snapshots
    snaps.get_latest_healthy = AsyncMock(return_value="guardian-h")
    snaps.list_snapshots = AsyncMock(return_value=list(listed))
    snaps.restore = AsyncMock(side_effect=restore if isinstance(restore, list) else None,
                              return_value=restore)
    snaps.delete = AsyncMock(return_value=True)
    snaps.safe_to_snapshot = AsyncMock(return_value=False)
    return snaps


@pytest.mark.parametrize(
    "action", [RecoveryAction.RESTART_CONTAINER, RecoveryAction.SNAPSHOT_ROLLBACK]
)
async def test_a_lock_taken_after_the_last_read_holds_restart_and_rollback(
    tmp_path, monkeypatch, action
):
    """The lock reads free at C3 and after the snapshot; a deploy takes it
    before the action: the hold sees it, nothing runs and nothing is counted."""
    monkeypatch.setattr(live_drop, "_spawn", _holder(_HELD_BY_A_DEPLOY))
    engine, path = _loaded_engine(tmp_path)
    snaps = _rollback_snapshots(engine)
    sent = AsyncMock(return_value=True)
    box = LockBox(lock=(0,))
    with _patched(box), patch.object(engine._dispatcher, "send", sent):
        result = await engine.execute(_drop_diagnosis(action))
    assert not box.sent("incus restart") and not box.sent("incus start")
    snaps.restore.assert_not_awaited()
    saved = _on_disk(path)
    assert result.waiting and saved["recovery_attempts"] == 0 and saved["last_recovery_at"] is None
    assert saved["current_state"] == "confirmed_dead" and saved["waiting_on_update_lock"] is True
    assert sent.await_args.args[0].title == "Genesis down — waiting for a deploy to finish"


@pytest.mark.parametrize("armed,on_live", [(False, True), (True, False)])
async def test_flag_off_or_off_live_restart_and_rollback_start_no_hold(
    monkeypatch, armed, on_live
):
    spawn = AsyncMock()
    monkeypatch.setattr(live_drop, "_spawn", spawn)
    engine = _engine(armed=armed)
    _rollback_snapshots(engine)
    box = LockBox(on_live=on_live)
    with _patched(box):
        assert (await engine._restart_container("genesis"))[0]
        assert (await engine._snapshot_rollback())[0]
    assert box.sent("incus restart genesis")
    spawn.assert_not_awaited()


async def test_each_hold_is_bounded_by_its_own_actions_timeouts(monkeypatch):
    """SF-4: restart 60 + 60 s + 30; rollback = the restore timeout x (2 + the
    newer snapshots it may delete) + 60; each plus the in-hold verdict's bound."""
    from genesis.guardian.recovery import _verdict_s
    from genesis.guardian.snapshots import RESTORE_TIMEOUT_S

    bounds = []

    @contextlib.asynccontextmanager
    async def hold(_config, *, approved, max_s):
        bounds.append(max_s)
        yield live_drop.Hold()

    monkeypatch.setattr(live_drop, "hold", hold)
    engine = _engine()
    _rollback_snapshots(engine, listed=("guardian-n2", "guardian-n1", "guardian-h"))
    with _patched(LockBox()):
        await engine._restart_container("genesis")
        await engine._snapshot_rollback()
    verdict = _verdict_s(engine._config)
    assert verdict == 82  # ProbeConfig defaults: probes + pause, then the re-read + pause (counted in sequence)
    assert bounds == [150 + verdict, RESTORE_TIMEOUT_S * 4 + 60 + verdict]


@pytest.mark.parametrize("status", ["running", ""])
async def test_a_rollback_whose_hold_ended_does_not_retry(monkeypatch, status):
    engine = _engine()
    snaps = _rollback_snapshots(engine, restore=[False, True], listed=("guardian-n", "guardian-h"))

    class Ended(live_drop.Hold):
        def still_held(self) -> bool:
            return snaps.restore.await_count == 0  # ends during the first restore

    @contextlib.asynccontextmanager
    async def hold(_config, *, approved, max_s):
        yield Ended()

    monkeypatch.setattr(live_drop, "hold", hold)
    monkeypatch.setattr(live_drop, "container_status", AsyncMock(return_value=status))
    ok, detail = await engine._snapshot_rollback()
    assert not ok and "the update.lock hold ended" in detail and "retry did not run" in detail
    snaps.delete.assert_not_awaited()
    assert snaps.restore.await_count == 1


async def test_a_restore_that_stopped_the_container_still_retries(monkeypatch):
    """The first restore stopped the container (ending the holder with it):
    a stopped container runs no deploy, so the delete-and-retry goes on."""

    class Ended(live_drop.Hold):
        def still_held(self) -> bool:
            return False

    @contextlib.asynccontextmanager
    async def hold(_config, *, approved, max_s):
        yield Ended()

    monkeypatch.setattr(live_drop, "hold", hold)
    monkeypatch.setattr(live_drop, "container_status", AsyncMock(return_value="stopped"))
    engine = _engine()
    snaps = _rollback_snapshots(engine, restore=[False, True], listed=("guardian-n", "guardian-h"))
    ok, detail = await engine._snapshot_rollback()
    assert ok, detail
    snaps.delete.assert_awaited_once_with("guardian-n")
    assert snaps.restore.await_count == 2


_CLEAR = ("find /tmp", "drop_caches", "--no-block genesis-server")


def _recorded(inner):
    """``inner``, also recording every call's full argv."""
    seen = []

    async def box(*args, **kw):
        seen.append(args)
        return await inner(*args, **kw)

    box.inner = inner
    return box, seen


def _root_execs(seen):
    return [a for a in seen if a[:2] == ("incus", "exec") and a[3:4] == ("--",) and a[4] != "su"]


async def test_armed_resource_clear_is_one_exec_under_update_lock():
    """SF-5: the cleanup and the queued restart take the lock once, no gap."""
    from genesis.guardian.recovery import _UNDER_LOCK

    box, seen = _recorded(LockBox())
    with _patched(box):
        ok, _ = await _engine()._resource_clear("genesis")
    ran = [a[-1] for a in seen if any(n in a[-1] for n in _CLEAR)]
    assert ok and len(ran) == 1 and all(n in ran[0] for n in _CLEAR)
    assert ran[0].startswith(_UNDER_LOCK("", hold=True).rstrip())
    assert not _root_execs(seen)  # no exec as root outside the lock


@pytest.mark.parametrize("armed,on_live", [(False, True), (True, False)])
async def test_flag_off_or_off_live_resource_clear_is_unchanged(armed, on_live):
    box, seen = _recorded(LockBox(on_live=on_live))
    with _patched(box):
        await _engine(armed=armed)._resource_clear("genesis")
    assert [a[4] for a in _root_execs(seen)] == ["find", "bash"]
    assert box.inner.sent("--no-block") == [_RESTART]


async def test_a_held_resource_clear_ran_nothing_and_costs_nothing(tmp_path):
    engine, path = _loaded_engine(tmp_path)
    with _patched(LockBox(queue=75)):
        result = await engine.execute(_drop_diagnosis(RecoveryAction.RESOURCE_CLEAR))
    saved = _on_disk(path)
    assert result.waiting and saved["recovery_attempts"] == 0 and saved["last_recovery_at"] is None


def _episode(tmp_path):
    engine, path = _loaded_engine(tmp_path, _PRIOR)
    st = engine._sm.state
    st.recovery_attempts, st.last_recovery_at = 2, "2026-11-20T09:00:00+00:00"
    st.down_alert_sent = True
    return engine, path, dict(st.to_dict())


@pytest.mark.parametrize("verdict", ["recovered", "stood_down", "expired"])
async def test_an_approval_that_no_longer_stands_at_the_last_moment_runs_nothing(
    tmp_path, verdict
):
    """SF-1: the verdict is read after the snapshot, right before the action
    (in execute() for every action but the two judged inside their hold); the
    engine puts the state back first (counters, stamp, state, drop record),
    and check.py then applies the verdict's effects."""
    engine, path, before = _episode(tmp_path)
    order = []
    take = AsyncMock(side_effect=lambda **_k: order.append("snapshot") or "pre-recovery-1")
    ran = AsyncMock()

    async def still_stands():
        order.append("verdict")
        return verdict

    with (
        _patched(LockBox()),
        patch.object(engine, "_execute_action", ran),
        patch.object(engine._snapshots, "safe_to_snapshot", AsyncMock(return_value=True)),
        patch.object(engine._snapshots, "take", take),
    ):
        result = await engine.execute(
            _drop_diagnosis(RecoveryAction.RESTART_SERVICES), still_stands=still_stands
        )
    ran.assert_not_awaited()
    assert order == ["snapshot", "verdict"]
    assert result.stood_down and not result.success and not result.waiting
    assert result.detail == verdict
    assert _on_disk(path) == before == engine._sm.state.to_dict()


async def test_an_approval_that_stands_at_the_last_moment_runs():
    engine = _engine()
    ran = AsyncMock(return_value=(False, "x"))
    with _patched(LockBox()), patch.object(engine, "_execute_action", ran):
        result = await engine.execute(
            _drop_diagnosis(RecoveryAction.RESTART_SERVICES),
            still_stands=AsyncMock(return_value="stands"),
        )
    ran.assert_awaited_once()
    assert not result.stood_down


# ── #5099 item 3: the I/O-triage kill names one process, not a pid number ────


@pytest.mark.parametrize(
    "now,killed", [(1000, True), (2000, False), (None, False)]
)
async def test_kill_pid_refuses_a_pid_whose_starttime_changed(monkeypatch, now, killed):
    sudo = AsyncMock(return_value=(0, "", ""))
    monkeypatch.setattr(cgroup_ops, "list_container_pids", lambda _c: [4242])
    monkeypatch.setattr(cgroup_ops, "read_starttime", lambda _pid: now)
    monkeypatch.setattr(cgroup_ops, "_run_subprocess", sudo)
    assert await cgroup_ops.kill_pid(4242, container="genesis", expect_start=1000) is killed
    assert sudo.await_count == int(killed)


async def test_io_triage_kills_the_sampled_process_only(monkeypatch):
    kill = AsyncMock(return_value=True)
    monkeypatch.setattr(
        cgroup_ops, "find_top_io_pids_rate",
        lambda *_a: [{"pid": 4242, "comm": "w", "total_rate": 9e6, "starttime": 1000}],
    )
    monkeypatch.setattr(cgroup_ops, "read_io_pressure", lambda *_a: None)
    monkeypatch.setattr(cgroup_ops, "kill_pid", kill)
    with _patched(LockBox()):
        await _engine()._io_triage("genesis")
    assert kill.await_args.kwargs["expect_start"] == 1000
    # The cumulative fallback has no starttime: today's cgroup check only.
    monkeypatch.setattr(cgroup_ops, "find_top_io_pids_rate", lambda *_a: [])
    monkeypatch.setattr(
        cgroup_ops, "find_top_io_pids",
        lambda *_a, **_k: [{"pid": 7, "comm": "w", "read_bytes": 1, "write_bytes": 1,
                            "total_bytes": 2}],
    )
    with _patched(LockBox()):
        await _engine()._io_triage("genesis")
    assert kill.await_args.kwargs["expect_start"] is None


# ── #5182 round 1 ────────────────────────────────────────────────────────────


def test_the_armed_cleanup_is_bounded_inside_the_container():
    """A stall the host timeout cannot end (it kills only the incus client):
    each cleanup command carries its own bound, and says its status."""
    from genesis.guardian import recovery

    cmd = recovery._clear_cmd()
    # timeout outside sudo: a narrow sudoers rule for the command still matches
    assert "timeout -k 5 30 sudo -n find /tmp" in cmd
    assert "timeout -k 5 10 sudo -n sh -c 'sync && echo 1 > /proc/sys/vm/drop_caches'" in cmd
    # waited on in the background for at most both bounds and their kill margins
    assert ") </dev/null >/dev/null 2>&1 & c=$!" in cmd and "[ $n -lt 50 ]" in cmd
    assert "cleanup_rc=unfinished" in cmd and "cleanup_rc=$?" in cmd


_STUBS = {
    # the cache drop is answered here, never run: no test writes /proc/sys
    "sudo": '[ "$1" = -n ] && shift\n'
    'case "$*" in *drop_caches*) echo "$*" >> "$HOME/dropped"; exit 0;; esac\nexec "$@"',
    "find": "exec sleep 60",  # a cleanup that never ends on its own
    # `timeout` stuck on a child in uninterruptible I/O never returns
    "stuck-timeout": "exec sleep 60",
    "sync": "exit 0",
    "systemctl": 'case "$*" in *--no-block*) echo "$*" >> "$HOME/queued"; exit 0;; esac\nexit 1',
}


@pytest.mark.parametrize("stuck", [False, True])
async def test_a_stalled_cleanup_still_reaches_the_queued_restart(tmp_path, monkeypatch, stuck):
    """The REAL resolver on a scratch HOME, `incus exec` replaced by a local
    bash that, like incus, leaves the command running when its client times
    out. The cleanup's bounds (shrunk to 1 s) end the stall in the container:
    the restart is queued, the lock released, and the failure said."""
    import os
    import signal
    import time

    from genesis.guardian import recovery

    (tmp_path / "bin").mkdir()
    for name, body in _STUBS.items():
        if name == "stuck-timeout":
            if not stuck:
                continue
            name = "timeout"  # shadows coreutils' timeout: it waits forever
        (tmp_path / "bin" / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / "bin" / name).chmod(0o755)
    home = tmp_path / "user"
    (home / ".genesis" / "locks").mkdir(parents=True)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "GENESIS_HOME")
    }
    env.update(
        HOME=str(home),
        GENESIS_LOCK_SCAN_UNDER=str(tmp_path),
        PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}",
    )
    monkeypatch.setattr(recovery, "_CLEAR_FIND_S", 1, raising=False)
    monkeypatch.setattr(recovery, "_CLEAR_SYNC_S", 1, raising=False)
    monkeypatch.setattr(recovery, "_CLEAR_KILL_S", 1, raising=False)  # waited on 4 s at most
    box, procs = LockBox(), []

    async def container(*args, timeout=10.0, **kw):
        if args[:2] != ("incus", "exec") or "--no-block genesis-server" not in args[-1]:
            return await box(*args, timeout=timeout, **kw)
        proc = await asyncio.create_subprocess_exec(
            "bash", "-c", args[-1], env=env, start_new_session=True,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        procs.append(proc)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), min(timeout, 8.0))
        except TimeoutError:
            return -1, "", "timeout"  # as incus: the container command runs on
        box.restarts += (home / "queued").exists()
        return proc.returncode, out.decode(), err.decode()

    t0 = time.monotonic()
    try:
        with _patched(container):
            ok, detail = await _engine()._resource_clear("genesis")
    finally:
        for proc in procs:
            # The whole group, even once bash has exited: an abandoned cleanup
            # (by design) outlives it in the same group and must not outlive
            # the test.
            if proc.pid > 1:  # never killpg(1)
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
    assert (home / "queued").exists(), "the stalled cleanup never reached the restart"
    assert ok and "the cleanup failed" in detail, detail
    assert time.monotonic() - t0 < 8
    if not stuck:  # the cache drop was asked for, and answered by the stub
        assert "drop_caches" in (home / "dropped").read_text()
    assert _sh(live_drop._LOCK_PROBE, home / ".genesis").returncode == 0  # released


@pytest.mark.parametrize("rc", ["0", "1", "unfinished"])
async def test_a_failed_cleanup_is_said_even_when_the_restart_succeeds(caplog, rc):
    """The cleanup's own status (its marker line), not the restart's exit."""
    box = LockBox()

    async def container(*args, timeout=10.0, **kw):
        got = await box(*args, timeout=timeout, **kw)
        if "drop_caches" in args[-1]:
            return got[0], f"a banner\ncleanup_rc={rc}", got[2]
        return got

    with _patched(container), caplog.at_level(logging.WARNING):
        ok, detail = await _engine()._resource_clear("genesis")
    assert ok
    if rc == "0":
        assert detail == "genesis-server started"
    else:
        assert detail.startswith("genesis-server started; the cleanup failed"), detail
        assert any("cleanup failed" in r.getMessage() for r in caplog.records)


def _statuses(*said):
    """container_status' successive answers, the last repeating."""
    said = list(said)
    return AsyncMock(side_effect=lambda _c: said.pop(0) if len(said) > 1 else said[0])


@pytest.mark.parametrize(
    "said,retries,restores",
    [
        (("stopped", "stopped", "running"), False, 1),
        (("stopped",), True, 2),
        (("stopped", "running"), False, 0),  # running at the last moment: nothing restored
    ],
)
async def test_an_armed_rollback_with_no_holder_of_ours_retries_only_while_stopped(
    monkeypatch, said, retries, restores
):
    """Unreadable at hold time with the container stopped: no holder of ours,
    so the last moment and the retry ask the container's status (not a hold
    that was never held); hold time, last moment, retry, in that order."""
    monkeypatch.setattr(live_drop, "_spawn", _holder("exit 74"))
    monkeypatch.setattr(live_drop, "container_status", _statuses(*said))
    engine = _engine()
    snaps = _rollback_snapshots(engine, restore=[False, True], listed=("guardian-n", "guardian-h"))
    with _patched(LockBox()):
        ok, detail = await engine._snapshot_rollback()
    assert ok is retries, detail
    assert snaps.restore.await_count == restores
    assert snaps.delete.await_count == int(retries)


async def test_an_owner_approved_unreadable_rollback_retries_as_before(monkeypatch):
    """The owner approved acting on an unreadable lock: no hold is meant, so the
    retry goes on with the container running, as before this PR."""
    monkeypatch.setattr(live_drop, "_spawn", _holder("exit 74"))
    monkeypatch.setattr(live_drop, "container_status", _statuses("running"))
    engine = _engine()
    engine._approved = True
    snaps = _rollback_snapshots(engine, restore=[False, True], listed=("guardian-n", "guardian-h"))
    with _patched(LockBox()):
        ok, detail = await engine._snapshot_rollback()
    assert ok, detail
    assert snaps.restore.await_count == 2 and snaps.delete.await_count == 1


async def test_flag_off_a_rollback_retries_without_reading_the_status(monkeypatch):
    spawn, status = AsyncMock(), _statuses("running")
    monkeypatch.setattr(live_drop, "_spawn", spawn)
    monkeypatch.setattr(live_drop, "container_status", status)
    engine = _engine(armed=False)
    snaps = _rollback_snapshots(engine, restore=[False, True], listed=("guardian-n", "guardian-h"))
    with _patched(LockBox()):
        ok, _ = await engine._snapshot_rollback()
    assert ok and snaps.restore.await_count == 2
    spawn.assert_not_awaited()
    status.assert_not_awaited()


async def test_a_hold_lost_between_two_deletes_stops_the_batch(monkeypatch):
    engine = _engine()
    snaps = _rollback_snapshots(
        engine, restore=[False, True], listed=("guardian-n2", "guardian-n1", "guardian-h")
    )

    class Lost(live_drop.Hold):
        def still_held(self) -> bool:
            return snaps.delete.await_count == 0  # ends during the first delete

    @contextlib.asynccontextmanager
    async def hold(_config, *, approved, max_s):
        yield Lost()

    monkeypatch.setattr(live_drop, "hold", hold)
    monkeypatch.setattr(live_drop, "container_status", _statuses("running"))
    ok, detail = await engine._snapshot_rollback()
    assert not ok and "the update.lock hold ended" in detail
    snaps.delete.assert_awaited_once_with("guardian-n2")
    assert snaps.restore.await_count == 1


async def test_the_hold_is_checked_at_the_last_moment_without_a_callback(monkeypatch):
    """No still_stands (a future caller): the approval is not judged, but a
    hold that ended before the restart still stops it (CodeRabbit 4765735070)."""
    engine = _engine()
    assert engine._still_stands is None
    incus = AsyncMock(return_value=(0, "", ""))

    class Ended(live_drop.Hold):
        def still_held(self) -> bool:
            return False

    @contextlib.asynccontextmanager
    async def hold(_config, *, approved, max_s):
        yield Ended()

    monkeypatch.setattr(live_drop, "hold", hold)
    monkeypatch.setattr(live_drop, "container_status", _statuses("running"))
    with patch("genesis.guardian.recovery._run_subprocess", incus):
        ok, detail = await engine._restart_container("genesis")
    assert not ok and "the update.lock hold ended" in detail
    incus.assert_not_awaited()


async def test_a_last_moment_check_that_raises_restores_the_checkpoint(tmp_path):
    engine, path, before = _episode(tmp_path)
    ran = AsyncMock()

    async def still_stands():
        raise RuntimeError("the pause state could not be read")

    with (
        _patched(LockBox()),
        patch.object(engine, "_execute_action", ran),
        patch.object(engine._snapshots, "safe_to_snapshot", AsyncMock(return_value=False)),
        pytest.raises(RuntimeError, match="pause state"),
    ):
        await engine.execute(
            _drop_diagnosis(RecoveryAction.RESTART_SERVICES), still_stands=still_stands
        )
    ran.assert_not_awaited()
    assert _on_disk(path) == before == engine._sm.state.to_dict()


# ── #5182 round 2: the two held actions judge the approval inside the hold ────

_IN_HOLD = [
    RecoveryAction.RESTART_CONTAINER,
    RecoveryAction.SNAPSHOT_ROLLBACK,
    RecoveryAction.VENV_REBUILD,
]


def _spawn_seen(monkeypatch, order):
    """The conftest holder, recording when the hold's client starts."""
    local = live_drop._spawn

    async def spawn(*args, **kw):
        order.append("hold")
        return await local(*args, **kw)

    monkeypatch.setattr(live_drop, "_spawn", spawn)


def _back():
    """The probe after a successful action: Genesis is back (no real probes)."""
    return patch(
        "genesis.guardian.recovery.collect_all_signals",
        AsyncMock(return_value=MagicMock(all_alive=True)),
    )


def _acted(box, snaps) -> bool:
    return bool(
        box.sent("incus restart") or box.sent("incus start") or box.sent("genesis/.venv")
    ) or snaps.restore.await_count > 0


@pytest.mark.parametrize("verdict", ["recovered", "stood_down"])
@pytest.mark.parametrize("action", _IN_HOLD)
async def test_genesis_recovering_during_the_hold_handshake_runs_nothing(
    tmp_path, monkeypatch, action, verdict
):
    """The verdict reads "stands" until the hold's client starts, then Genesis
    is back (or the Guardian stands down): nothing reaches incus, and the end
    state is a DENY's (the counters as before the APPROVE, the latch clear once
    check.py applies it); a recovery is also handed to the state machine."""
    from genesis.guardian import check
    from genesis.guardian.health_signals import HealthSnapshot, SignalResult

    order = []
    _spawn_seen(monkeypatch, order)
    back = verdict == "recovered"
    snap = HealthSnapshot(signals={"health_api": SignalResult("health_api", back, 1.0, "", "t")})
    named = verdict

    async def judged(_config):
        order.append("verdict")
        return (named if "hold" in order else "stands"), snap

    monkeypatch.setattr(check, "_approval_verdict", judged)
    engine, path, before = _episode(tmp_path)
    snaps = _rollback_snapshots(engine)
    last = check._LastMoment(engine._config)
    box = LockBox()
    with _patched(box):
        result = await engine.execute(_drop_diagnosis(action), still_stands=last)
    assert not _acted(box, snaps), box.calls
    assert result.stood_down and not result.waiting and result.detail == verdict
    assert _on_disk(path) == before == engine._sm.state.to_dict()
    channel = AsyncMock()
    with patch.object(engine._sm, "process") as process:
        assert await last.apply(result, engine._sm, channel, action.value)
    said = channel.send_text.await_args.args[0]
    assert ("recovered on its own before it started" if back
            else "paused (or the Guardian stood down) just before it started") in said, said
    if back:
        process.assert_called_once_with(snap)
    else:
        process.assert_not_called()
    assert engine._sm.state.down_alert_sent is False


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
@pytest.mark.parametrize("action", _IN_HOLD)
async def test_a_verdict_that_raises_inside_the_hold_restores_and_propagates(
    tmp_path, monkeypatch, action, error
):
    """Condition C: raised inside the action, it is neither swallowed into
    "Recovery failed" nor counted; the checkpoint is put back first."""
    order = []
    _spawn_seen(monkeypatch, order)

    async def still_stands():
        if "hold" in order:
            raise error("the pause state could not be read")
        return "stands"

    engine, path, before = _episode(tmp_path)
    snaps = _rollback_snapshots(engine)
    sent = AsyncMock(return_value=True)
    box = LockBox()
    with (
        _patched(box),
        patch.object(engine._dispatcher, "send", sent),
        pytest.raises(error, match="pause state"),
    ):
        await engine.execute(_drop_diagnosis(action), still_stands=still_stands)
    assert not _acted(box, snaps), box.calls
    assert not any("Recovery failed" in c.args[0].title for c in sent.await_args_list)
    assert _on_disk(path) == before == engine._sm.state.to_dict()


@pytest.mark.parametrize("action", _IN_HOLD)
async def test_a_verdict_that_outlives_the_hold_runs_nothing(tmp_path, monkeypatch, action):
    """Condition B: the hold lapsed during a slow verdict that still stands,
    with the container running: nothing runs unheld, and nothing is counted."""
    judged = []

    class Lapsing(live_drop.Hold):
        def still_held(self) -> bool:
            return not judged

    @contextlib.asynccontextmanager
    async def hold(_config, *, approved, max_s):
        yield Lapsing()

    async def still_stands():
        judged.append(1)
        return "stands"

    monkeypatch.setattr(live_drop, "hold", hold)
    monkeypatch.setattr(live_drop, "container_status", _statuses("running"))
    engine, path = _loaded_engine(tmp_path)
    snaps = _rollback_snapshots(engine)
    box = LockBox()
    with _patched(box):
        result = await engine.execute(_drop_diagnosis(action), still_stands=still_stands)
    assert judged and not _acted(box, snaps), box.calls
    assert result.waiting and "the update.lock hold ended" in result.detail
    saved = _on_disk(path)
    assert saved["recovery_attempts"] == 0 and saved["last_recovery_at"] is None


@pytest.mark.parametrize("action", _IN_HOLD)
async def test_the_held_actions_are_judged_once_inside_the_hold(monkeypatch, action):
    order = []
    _spawn_seen(monkeypatch, order)

    async def still_stands():
        order.append("verdict")
        return "stands"

    engine = _engine()
    snaps = _rollback_snapshots(engine)
    snaps.restore.side_effect = lambda _n: order.append("act") or True
    box = LockBox()

    async def container(*args, **kw):  # the act recorded when incus receives it
        if args[:2] in (("incus", "restart"), ("incus", "start")) or (
            args[:2] == ("incus", "exec") and ".venv" in str(args[-1])
        ):
            order.append("act")
        return await box(*args, **kw)

    with _patched(container), _back():
        result = await engine.execute(_drop_diagnosis(action), still_stands=still_stands)
    assert order == ["hold", "verdict", "act"] and not result.stood_down


@pytest.mark.parametrize("action", [a for a in _EVERY if a not in _IN_HOLD])
async def test_every_other_action_is_judged_once_before_it_runs(action):
    engine = _engine()
    order = []

    async def still_stands():
        order.append("verdict")
        return "stands"

    ran = AsyncMock(side_effect=lambda *_a: order.append("act") or (False, "x"))
    with _patched(LockBox()), patch.object(engine, "_execute_action", ran):
        await engine.execute(_drop_diagnosis(action), still_stands=still_stands)
    assert order == ["verdict", "act"]


async def test_an_earlier_runs_verdict_is_never_used_again(monkeypatch):
    """still_stands lives for one execute(): a later run given none runs
    without judging, never on the earlier run's verdict."""
    calls = []

    async def first():
        calls.append(1)
        return "stands"

    engine = _engine()
    _rollback_snapshots(engine)
    box = LockBox()
    with _patched(box), _back():
        await engine.execute(
            _drop_diagnosis(RecoveryAction.RESTART_CONTAINER), still_stands=first
        )
        engine._sm.state.recovery_attempts, engine._sm.state.last_recovery_at = 0, None
        await engine.execute(_drop_diagnosis(RecoveryAction.RESTART_CONTAINER))
    assert calls == [1] and len(box.sent("incus restart")) == 2


@pytest.mark.parametrize("verdict,stood", [("recovered", True), ("stands", False)])
async def test_a_rollback_with_no_healthy_snapshot_is_judged_before_it_fails(verdict, stood):
    """Round 2 review: nothing to restore must not count a failure for an
    approval that no longer stands; it stands down as at the hold."""
    from genesis.guardian import recovery

    engine = _engine()
    snaps = _rollback_snapshots(engine)
    snaps.get_latest_healthy = AsyncMock(return_value=None)
    engine._still_stands = AsyncMock(return_value=verdict)
    ok, detail = await engine._snapshot_rollback()
    assert not ok
    assert isinstance(detail, recovery._StoodDown) is stood, detail
    assert (detail == "recovered") if stood else detail.startswith("No healthy snapshot")
    snaps.restore.assert_not_awaited()


# ── #5182 round 3: what the act runs on is read again right before it ─────────


@pytest.mark.parametrize(
    "action", [RecoveryAction.RESTART_CONTAINER, RecoveryAction.RESTART_SERVICES]
)
async def test_a_probe_back_on_its_re_read_runs_nothing(tmp_path, monkeypatch, action):
    """CodeRabbit 4732079801: the heartbeat fails at once, and Genesis is back
    while the pause check is still pending. The real collection keeps the stale
    failure; its re-read finds it alive, so the verdict is "recovered" and
    nothing runs, for a held action and an execute()-level one alike."""
    from genesis.guardian import check, health_signals
    from genesis.guardian.health_signals import PauseState, SignalResult

    back = []

    def probe(name, alive=lambda: True):
        async def read(_config):
            return SignalResult(name, alive(), 1.0, "", "t")
        return AsyncMock(side_effect=read)

    probes = {n: probe(n) for n in _probe_names()}
    probes["heartbeat_canary"] = probe("heartbeat_canary", lambda: bool(back))
    for name, mock in probes.items():
        monkeypatch.setattr(health_signals, f"probe_{name}", mock)

    async def pause(_config):  # pending while Genesis comes back
        back.append(1)
        return PauseState(paused=False)

    monkeypatch.setattr(health_signals, "check_pause_state", pause)
    monkeypatch.setattr(check, "reread_failed", health_signals.reread_failed)
    engine, path, before = _episode(tmp_path)
    engine._config.maintenance_file = str(tmp_path / "maintenance")
    engine._config.state_dir = str(tmp_path)
    snaps = _rollback_snapshots(engine)
    ran = AsyncMock(return_value=(True, "ran"))
    last = check._LastMoment(engine._config)
    box = LockBox()
    with _patched(box), patch.object(engine, "_restart_services", ran):
        result = await engine.execute(_drop_diagnosis(action), still_stands=last)
    assert not _acted(box, snaps) and not ran.await_count, box.calls
    assert result.stood_down and result.detail == "recovered"
    assert last.snapshot.all_alive and last.snapshot.signals["heartbeat_canary"].alive
    assert probes["heartbeat_canary"].await_count == 2  # read, then read again
    assert all(m.await_count == 1 for n, m in probes.items() if n != "heartbeat_canary")
    assert _on_disk(path) == before


def _probe_names():
    return ("container_exists", "icmp_reachable", "health_api",
            "heartbeat_canary", "log_freshness", "io_saturation")


@pytest.mark.parametrize(
    "fresh,deleted",
    [
        (("guardian-n3", "guardian-n1", "guardian-h"), ["guardian-n1"]),
        (("guardian-n1",), []),  # the healthy snapshot is gone: delete nothing
    ],
)
async def test_a_failed_restore_deletes_only_what_both_listings_call_newer(fresh, deleted):
    """Class audit (round 3): the listing that sized the hold is minutes old by
    a failed restore; it is read again inside the hold, and only a snapshot
    newer than the healthy one in both is deleted. No healthy snapshot in the
    fresh listing, nothing is deleted and nothing is retried (as on main)."""
    engine = _engine()
    snaps = _rollback_snapshots(
        engine, restore=[False, True], listed=("guardian-n2", "guardian-n1", "guardian-h")
    )
    snaps.list_snapshots = AsyncMock(side_effect=[
        ["guardian-n2", "guardian-n1", "guardian-h"], list(fresh),
    ])
    with _patched(LockBox()):
        ok, detail = await engine._snapshot_rollback()
    assert snaps.list_snapshots.await_count == 2
    assert [c.args[0] for c in snaps.delete.await_args_list] == deleted
    assert ok is bool(deleted), detail
    assert snaps.restore.await_count == 1 + bool(deleted)
