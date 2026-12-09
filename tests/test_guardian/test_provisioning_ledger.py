"""Provisioning ledger tests — rate window counts executed (incl. unverified)."""

from __future__ import annotations

import json
import multiprocessing
import os
import stat
from datetime import UTC, datetime, timedelta

import pytest

from genesis.guardian.provisioning.ledger import ProvisioningLedger


def test_record_then_count(tmp_path):
    led = ProvisioningLedger(tmp_path)
    assert led.actions_in_window() == 0
    led.record_action("grow_vm_disk", "scsi1 +32G", ok=True, verified=True)
    assert led.actions_in_window() == 1


def test_unverified_still_counts(tmp_path):
    led = ProvisioningLedger(tmp_path)
    led.record_action("grow_vm_disk", "scsi1 +32G", ok=False, verified=False)
    assert led.actions_in_window() == 1, "unverified mutation must count against cap"


def test_old_entries_outside_window_not_counted(tmp_path):
    led = ProvisioningLedger(tmp_path)
    old = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    ledger_file = tmp_path / "provisioning" / "ledger.json"
    ledger_file.parent.mkdir(parents=True, exist_ok=True)
    ledger_file.write_text(json.dumps([
        {"ts": old, "action": "grow_vm_disk", "requested": "x", "ok": True, "verified": True},
    ]))
    assert led.actions_in_window(days=7) == 0


def test_atomic_write_is_0600(tmp_path):
    led = ProvisioningLedger(tmp_path)
    led.record_action("grow_vm_memory", "24576MiB", ok=True, verified=True)
    f = tmp_path / "provisioning" / "ledger.json"
    assert f.exists()
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600


@pytest.mark.parametrize("invalid", ["{ not json", "{}", "[null]", '[{"action":"grow_vm_disk"}]'])
def test_invalid_ledger_is_preserved(tmp_path, invalid):
    led = ProvisioningLedger(tmp_path)
    f = tmp_path / "provisioning" / "ledger.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(invalid)
    with pytest.raises(RuntimeError, match="provisioning ledger"):
        led.actions_in_window()
    assert not led.record_action("grow_vm_disk", "scsi0 +10G", True, True)
    assert f.read_text() == invalid


@pytest.mark.parametrize("invalid", [
    {"verified": "false"}, {"target_bytes": "123"}, {"resolved_ts": "unknown"}, {"upid": []},
])
def test_invalid_action_fields_cannot_clear_a_protection(tmp_path, invalid):
    led = ProvisioningLedger(tmp_path)
    assert led.record_action("grow_vm_disk", "scsi0 +10G", False, False)
    path = tmp_path / "provisioning" / "ledger.json"
    entries = json.loads(path.read_text())
    entries[0].update(invalid)
    original = json.dumps(entries)
    path.write_text(original)
    with pytest.raises(RuntimeError, match="provisioning ledger"):
        led.actions_in_window()
    assert path.read_text() == original


def test_disk_verification_cannot_mark_a_newer_grow(tmp_path):
    led = ProvisioningLedger(tmp_path)
    assert led.record_action("grow_vm_disk", "scsi0 +10G", False, False, target_bytes=10)
    observed = led.latest_unverified_disk("scsi0")
    assert led.record_action("grow_vm_disk", "scsi0 +10G", False, False, target_bytes=20)
    assert not led.mark_latest_disk_verified("scsi0", expected=observed)
    assert led.latest_unverified_disk("scsi0")["target_bytes"] == 20


def _append_in_process(path, started, entered, release):
    class PausingLedger(ProvisioningLedger):
        def _atomic_write(self, path, obj):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("test did not release the writer")
            return super()._atomic_write(path, obj)

    started.set()
    assert PausingLedger(path).record_action("grow_vm_disk", "scsi0 +10G", True, True)


def test_independent_processes_serialize_ledger_updates(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    first_started, first_entered, release_first = (ctx.Event() for _ in range(3))
    second_started, second_entered, release_second = (ctx.Event() for _ in range(3))
    release_second.set()
    first = ctx.Process(
        target=_append_in_process, args=(tmp_path, first_started, first_entered, release_first),
    )
    second = ctx.Process(
        target=_append_in_process, args=(tmp_path, second_started, second_entered, release_second),
    )
    first.start()
    try:
        assert first_entered.wait(10)
        second.start()
        assert second_started.wait(10)
        second_entered.wait(1)
    finally:
        release_first.set()
        for child in (first, second):
            if child.pid is not None:
                child.join(10)
                if child.is_alive():
                    child.terminate()
                    child.join(5)
    assert first.exitcode == second.exitcode == 0
    assert ProvisioningLedger(tmp_path).actions_in_window() == 2


def _leave_intent_on_process_exit(path, recorded):
    ledger = ProvisioningLedger(path)
    with ledger.execution_lock("grow_"):
        assert ledger.record_action(
            "grow_vm_disk", "scsi0 +10G", False, False, target_bytes=20,
            row_id="interrupted", dispatch_pending=True,
        )
        recorded.set()
        os._exit(0)


def test_process_exit_releases_execution_lock_but_keeps_the_intent(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    recorded = ctx.Event()
    child = ctx.Process(target=_leave_intent_on_process_exit, args=(tmp_path, recorded))
    child.start()
    try:
        assert recorded.wait(10)
        child.join(10)
        assert child.exitcode == 0
    finally:
        if child.is_alive():
            child.kill()
            child.join(5)
    ledger = ProvisioningLedger(tmp_path)
    with ledger.execution_lock("grow_"):
        assert ledger.pending_dispatch("grow_")["row_id"] == "interrupted"
    assert ledger.pending_dispatch("vzdump") is None
    assert ledger.reconcile_dispatch("interrupted", "applied", "Disk size confirmed.")
    assert ledger.pending_dispatch("grow_") is None
    assert ledger.actions_in_window(action_prefix="grow_") == 1


def test_proposal_damper(tmp_path):
    led = ProvisioningLedger(tmp_path)
    assert led.hours_since_last_proposal() is None
    led.mark_proposed()
    hrs = led.hours_since_last_proposal()
    assert hrs is not None and hrs < 0.1


_GIB = 1024**3


def test_latest_unverified_disk_none_when_empty(tmp_path):
    led = ProvisioningLedger(tmp_path)
    assert led.latest_unverified_disk("scsi1") is None


def test_latest_unverified_disk_returns_unverified_entry(tmp_path):
    led = ProvisioningLedger(tmp_path)
    led.record_action("grow_vm_disk", "scsi1 +32G", ok=False, verified=False,
                      target_bytes=64 * _GIB)
    pend = led.latest_unverified_disk("scsi1")
    assert pend is not None and pend["target_bytes"] == 64 * _GIB


def test_latest_unverified_disk_none_when_verified(tmp_path):
    led = ProvisioningLedger(tmp_path)
    led.record_action("grow_vm_disk", "scsi1 +32G", ok=True, verified=True,
                      target_bytes=64 * _GIB)
    assert led.latest_unverified_disk("scsi1") is None


def test_latest_unverified_disk_is_per_disk_and_latest(tmp_path):
    led = ProvisioningLedger(tmp_path)
    led.record_action("grow_vm_disk", "scsi1 +32G", ok=False, verified=False,
                      target_bytes=64 * _GIB)          # scsi1 unverified
    led.record_action("grow_vm_disk", "virtio0 +8G", ok=True, verified=True,
                      target_bytes=40 * _GIB)          # different disk, verified
    # scsi1 substring must not false-match "scsi10"
    led.record_action("grow_vm_disk", "scsi10 +8G", ok=False, verified=False,
                      target_bytes=8 * _GIB)
    assert led.latest_unverified_disk("scsi1")["target_bytes"] == 64 * _GIB
    assert led.latest_unverified_disk("virtio0") is None


def test_mark_latest_disk_verified_clears_latch(tmp_path):
    led = ProvisioningLedger(tmp_path)
    led.record_action("grow_vm_disk", "scsi1 +32G", ok=False, verified=False,
                      target_bytes=64 * _GIB)
    observed = led.latest_unverified_disk("scsi1")
    assert observed is not None and led.mark_latest_disk_verified("scsi1", expected=observed)
    assert led.latest_unverified_disk("scsi1") is None
    # does NOT add a new mutation (rate cap unchanged)
    assert led.actions_in_window() == 1


# ── per-class rate caps + two-phase backup state (vzdump slice) ───────────


def test_action_prefix_scopes_the_count(tmp_path):
    """Grows and backups have separate budgets — neither consumes the other's."""
    led = ProvisioningLedger(tmp_path)
    led.record_action("grow_vm_disk", "scsi1 +32G", ok=True, verified=True)
    led.record_action("grow_vm_memory", "24576MiB", ok=True, verified=True)
    led.record_action("vzdump", "vmid 100 -> storage backup", ok=True,
                      verified=False, upid="UPID:pve:0001:0002:0003:vzdump:100:u@pve!t:")
    assert led.actions_in_window() == 3, "no prefix = legacy all-entries count"
    assert led.actions_in_window(action_prefix="grow_") == 2
    assert led.actions_in_window(action_prefix="vzdump") == 1


def test_record_action_stores_upid_only_when_given(tmp_path):
    led = ProvisioningLedger(tmp_path)
    led.record_action("grow_vm_disk", "scsi1 +8G", ok=True, verified=True)
    led.record_action("vzdump", "vmid 100", ok=True, verified=False,
                      upid="UPID:pve:0001:0002:0003:vzdump:100:u@pve!t:")
    entries = json.loads((tmp_path / "provisioning" / "ledger.json").read_text())
    assert "upid" not in entries[0]
    assert entries[1]["upid"].startswith("UPID:")


def test_latest_backup_returns_newest_vzdump_entry(tmp_path):
    led = ProvisioningLedger(tmp_path)
    assert led.latest_backup() is None
    led.record_action("vzdump", "first", ok=True, verified=True, upid="UPID:a:1:1:1:vzdump:100:u@p!t:")
    led.record_action("grow_vm_disk", "scsi1 +8G", ok=True, verified=True)
    led.record_action("vzdump", "second", ok=True, verified=False, upid="UPID:a:2:2:2:vzdump:100:u@p!t:")
    latest = led.latest_backup()
    assert latest is not None
    assert latest["requested"] == "second"
    assert latest["verified"] is False


def test_mark_latest_backup_verified_flips_in_place_no_new_entry(tmp_path):
    """Verification flips the START record — never appends (rate cap unchanged)."""
    led = ProvisioningLedger(tmp_path)
    upid = "UPID:a:2:2:2:vzdump:100:u@p!t:"
    led.record_action("vzdump", "vmid 100", ok=True, verified=False, upid=upid)
    assert led.actions_in_window(action_prefix="vzdump") == 1
    assert led.mark_latest_backup_verified(upid) is True
    entries = json.loads((tmp_path / "provisioning" / "ledger.json").read_text())
    assert len(entries) == 1, "flip must not append a second entry"
    assert entries[0]["verified"] is True
    assert entries[0]["ok"] is True
    assert "resolved_ts" in entries[0]
    assert led.actions_in_window(action_prefix="vzdump") == 1


def test_mark_latest_backup_verified_terminal_failure(tmp_path):
    led = ProvisioningLedger(tmp_path)
    upid = "UPID:a:3:3:3:vzdump:100:u@p!t:"
    led.record_action("vzdump", "vmid 100", ok=True, verified=False, upid=upid)
    assert led.mark_latest_backup_verified(upid, ok=False) is True
    entries = json.loads((tmp_path / "provisioning" / "ledger.json").read_text())
    assert entries[0]["ok"] is False
    assert entries[0]["verified"] is False
    assert led.actions_in_window(action_prefix="vzdump") == 1, \
        "a terminally-failed backup still counts against the backup cap"


def test_mark_latest_backup_verified_unknown_upid_is_noop(tmp_path):
    led = ProvisioningLedger(tmp_path)
    led.record_action("vzdump", "vmid 100", ok=True, verified=False,
                      upid="UPID:a:4:4:4:vzdump:100:u@p!t:")
    assert led.mark_latest_backup_verified("UPID:a:9:9:9:vzdump:100:u@p!t:") is False
    entries = json.loads((tmp_path / "provisioning" / "ledger.json").read_text())
    assert entries[0]["verified"] is False
