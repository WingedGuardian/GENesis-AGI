"""Behavioral tests for host_swap_apply / host_swap_remove (scripts/lib/host_swap.sh).

The functions are sourced from the REAL lib and driven under the callers' shell
mode (``set -euo pipefail`` — install_guardian.sh and the gateway redeploy verb
both run that way) with stubbed ``sudo``/``systemctl``/``systemd-detect-virt``/
``modinfo``/``zramctl`` on PATH plus HOSTSWAP_* path-override seams. A
``__DONE__`` sentinel printed after the call proves the function returned
instead of tripping errexit — every degrade path here must never abort an
install or a redeploy.

systemctl invocations are appended to a ``SYSTEMCTL_LOG`` file (the
test_memory_resilience.py idiom) so idempotency can assert "no systemd churn"
rather than just "no error".
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
LIB = REPO_ROOT / "scripts" / "lib" / "host_swap.sh"
INSTALL_GUARDIAN = REPO_ROOT / "scripts" / "install_guardian.sh"
GATEWAY = REPO_ROOT / "scripts" / "guardian-gateway.sh"
UPDATE_SH = REPO_ROOT / "scripts" / "update.sh"
WATCHDOG = REPO_ROOT / "src" / "genesis" / "guardian" / "watchdog.py"
DEPLOY_HEALTH = REPO_ROOT / "src" / "genesis" / "observability" / "snapshots" / "deploy_health.py"

_SUDO_PASSTHROUGH = """#!/bin/bash
if [ "$1" = "-n" ]; then shift; fi
exec "$@"
"""

# Passthrough except the privileged WRITE (tee) is refused.
_SUDO_TEE_FAIL = """#!/bin/bash
if [ "$1" = "-n" ]; then shift; fi
if [ "$1" = "tee" ]; then exit 1; fi
exec "$@"
"""

# sudo -n itself refused (no passwordless sudo).
_SUDO_N_FAIL = """#!/bin/bash
exit 1
"""

# systemctl stub: logs every invocation; `is-enabled` answers from env.
_SYSTEMCTL = """#!/bin/bash
echo "$@" >> "$SYSTEMCTL_LOG"
if [ "$1" = "is-enabled" ]; then echo "${SYSTEMCTL_IS_ENABLED:-disabled}"; exit 0; fi
exit 0
"""

# systemd-detect-virt: exit 1 = not a container (the default vantage).
_DETECT_VIRT_HOST = """#!/bin/bash
exit 1
"""
_DETECT_VIRT_CONTAINER = """#!/bin/bash
exit 0
"""

_MODINFO_OK = """#!/bin/bash
exit 0
"""
_MODINFO_FAIL = """#!/bin/bash
exit 1
"""

_ZRAMCTL = """#!/bin/bash
exit 0
"""

_MEMINFO_20G = "MemTotal:       20971520 kB\nMemFree:        1000000 kB\n"
_MEMINFO_2G = "MemTotal:       2097152 kB\nMemFree:        100000 kB\n"


def _sandbox(
    tmp_path,
    *,
    sudo=_SUDO_PASSTHROUGH,
    detect_virt=_DETECT_VIRT_HOST,
    modinfo=_MODINFO_OK,
    zramctl=_ZRAMCTL,
    meminfo=_MEMINFO_20G,
    swaps="",
    systemd_dir=True,
):
    """Build the stub bin/ + fixture files; return the env dict."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, body in [
        ("sudo", sudo),
        ("systemctl", _SYSTEMCTL),
        ("systemd-detect-virt", detect_virt),
        ("modinfo", modinfo),
    ]:
        p = bindir / name
        p.write_text(body)
        p.chmod(0o755)
    if zramctl is not None:
        p = bindir / "zramctl"
        p.write_text(zramctl)
        p.chmod(0o755)
    (tmp_path / "meminfo").write_text(meminfo)
    (tmp_path / "swaps").write_text("Filename Type Size Used Priority\n" + swaps)
    if systemd_dir:
        (tmp_path / "run-systemd").mkdir(exist_ok=True)
    (tmp_path / "systemctl.log").touch()
    return {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "HOSTSWAP_ETC_ROOT": str(tmp_path / "etc"),
        "HOSTSWAP_UNIT_DIR": str(tmp_path / "unitdir"),
        "HOSTSWAP_SYSTEMD_RUNTIME_DIR": str(tmp_path / "run-systemd"),
        "HOSTSWAP_MEMINFO": str(tmp_path / "meminfo"),
        "HOSTSWAP_PROC_SWAPS": str(tmp_path / "swaps"),
        "SYSTEMCTL_LOG": str(tmp_path / "systemctl.log"),
    }


def _run(env, fn="host_swap_apply", extra_env=None):
    """Source the real lib and invoke under the callers' `set -euo pipefail`."""
    if extra_env:
        env = {**env, **extra_env}
    script = f'set -euo pipefail; source "{LIB}"; {fn}; echo __DONE__'
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)


def _unit(tmp_path) -> Path:
    return tmp_path / "unitdir" / "zram-swap.service"


def _legacy_unit(tmp_path) -> Path:
    return tmp_path / "etc" / "systemd" / "system" / "zram-swap.service"


def _log(tmp_path) -> str:
    return (tmp_path / "systemctl.log").read_text()


# ── size formula ────────────────────────────────────────────────────────────


def test_size_capped_at_4gib_on_big_host(tmp_path):
    env = _sandbox(tmp_path)  # 20 GiB host → half=10240 > cap=4096
    res = _run(env, fn="_hostswap_size_mib")
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines()[0] == "4096"


def test_size_half_ram_on_small_host(tmp_path):
    env = _sandbox(tmp_path, meminfo=_MEMINFO_2G)  # 2 GiB host → 1024 MiB
    res = _run(env, fn="_hostswap_size_mib")
    assert res.stdout.splitlines()[0] == "1024"


def test_size_cap_env_override(tmp_path):
    env = _sandbox(tmp_path)  # 20 GiB host, cap raised to 8 GiB
    res = _run(env, fn="_hostswap_size_mib", extra_env={"HOSTSWAP_CAP_GIB": "8"})
    assert res.stdout.splitlines()[0] == "8192"


# ── apply: fresh install ────────────────────────────────────────────────────


def test_fresh_apply_installs_unit_and_enables(tmp_path):
    env = _sandbox(tmp_path)
    res = _run(env)
    assert res.returncode == 0, res.stderr
    assert "__DONE__" in res.stdout
    unit = _unit(tmp_path)
    assert unit.is_file()
    content = unit.read_text()
    # Size baked in from the formula; fixed device; zstd with fallback; prio 100.
    assert "--size 4096MiB --algorithm zstd" in content
    assert "|| zramctl /dev/zram0 --size 4096MiB" in content  # zstd fallback
    assert "swapon -p 100 /dev/zram0" in content
    # Always-fresh device (live-E2E findings): Ubuntu 6.8 ships ZERO static
    # devices → hot_add creates one; a stale device is hot_removed first
    # (--reset makes udev DELETE the node → "No such device" on configure).
    assert "cat /sys/class/zram-control/hot_add" in content
    assert "echo 0 > /sys/class/zram-control/hot_remove" in content
    assert "zramctl --reset" not in content  # reset is the bug — never in the unit
    # hot_add/hot_remove are async — udev must settle before zramctl touches it.
    assert content.count("udevadm settle") >= 2
    # never touch a zram0 carrying someone's filesystem.
    assert 'grep -q "^/dev/zram0 " /proc/mounts && exit 1' in content
    assert "$" not in content  # NO command substitution → no systemd escaping
    log = _log(tmp_path)
    assert "daemon-reload" in log
    assert "restart zram-swap.service" in log
    assert "enable zram-swap.service" in log
    assert "zram swap unit installed" in res.stdout


def test_fresh_apply_warns_when_not_yet_active(tmp_path):
    """Stubbed systemctl can't actually start swap → the outcome check WARNs."""
    env = _sandbox(tmp_path)
    res = _run(env)
    assert "WARNING: zram swap not (yet) active" in res.stdout


def test_verify_reports_active_device(tmp_path):
    """Once /proc/swaps shows the device, re-apply reports it active."""
    env = _sandbox(tmp_path)
    _run(env)  # install the unit first (so the foreign-zram guard passes)
    (tmp_path / "swaps").write_text(
        "Filename Type Size Used Priority\n/dev/zram0 partition 4194304 0 100\n"
    )
    res = _run(env)
    assert "zram swap active" in res.stdout
    assert "prio 100" in res.stdout


# ── apply: idempotency ──────────────────────────────────────────────────────


def test_idempotent_rerun_no_systemd_churn(tmp_path):
    env = _sandbox(tmp_path)
    _run(env)
    # Simulate the unit having started the device (the real steady state) —
    # the P2 retry-enable branch only fires when zram is INACTIVE.
    (tmp_path / "swaps").write_text(
        "Filename Type Size Used Priority\n/dev/zram0 partition 4194304 0 100\n"
    )

    # Mutating verbs only — the read-only `is-enabled` mask-check runs per
    # apply by design and must not count as churn.
    def _churn():
        return [
            line
            for line in _log(tmp_path).splitlines()
            if "daemon-reload" in line or "restart" in line
        ]

    churn_before = _churn()
    res = _run(env)
    assert res.returncode == 0
    assert "already in place" in res.stdout
    assert _churn() == churn_before  # zero new reload/enable calls


def test_ram_change_rerenders_unit(tmp_path):
    """write-if-different: a different computed size rewrites the unit."""
    env = _sandbox(tmp_path)
    _run(env)
    assert "--size 4096MiB" in _unit(tmp_path).read_text()
    (tmp_path / "meminfo").write_text(_MEMINFO_2G)
    res = _run(env)
    assert "zram swap unit installed" in res.stdout  # changed → re-applied
    assert "--size 1024MiB" in _unit(tmp_path).read_text()


# ── degrade-to-skip guards (each must return 0 under errexit) ───────────────


def test_skip_on_disable_env(tmp_path):
    env = _sandbox(tmp_path)
    res = _run(env, extra_env={"HOSTSWAP_DISABLE": "1"})
    assert res.returncode == 0
    assert "HOSTSWAP_DISABLE" in res.stdout
    assert not _unit(tmp_path).exists()


def test_skip_without_systemd(tmp_path):
    env = _sandbox(tmp_path, systemd_dir=False)
    res = _run(env)
    assert res.returncode == 0
    assert "not a systemd system" in res.stdout
    assert not _unit(tmp_path).exists()


def test_skip_in_container_vantage(tmp_path):
    """Guardian stack running inside LXC/Docker → zram needs the host kernel."""
    env = _sandbox(tmp_path, detect_virt=_DETECT_VIRT_CONTAINER)
    res = _run(env)
    assert res.returncode == 0
    assert "container vantage" in res.stdout
    assert not _unit(tmp_path).exists()


def test_skip_without_zramctl(tmp_path):
    env = _sandbox(tmp_path, zramctl=None)
    res = _run(env)
    assert res.returncode == 0
    assert "zramctl not available" in res.stdout
    assert not _unit(tmp_path).exists()


def test_skip_without_zram_module(tmp_path):
    env = _sandbox(tmp_path, modinfo=_MODINFO_FAIL)
    res = _run(env)
    assert res.returncode == 0
    assert "kernel module not available" in res.stdout
    assert not _unit(tmp_path).exists()


def test_skip_foreign_zram_not_shadowed(tmp_path):
    """zram-generator / an operator's own zram is active and OUR unit was never
    installed → leave their setup alone."""
    env = _sandbox(tmp_path, swaps="/dev/zram0 partition 8388608 0 100\n")
    res = _run(env)
    assert res.returncode == 0
    assert "external zram device already configured" in res.stdout
    assert not _unit(tmp_path).exists()


def test_skip_foreign_nonswap_zram_not_destroyed(tmp_path):
    """Codex P1: a zram-backed MOUNT never appears in /proc/swaps — the guard
    must also see a configured device via zramctl, or the unit's reset would
    destroy it."""
    busy_zramctl = '#!/bin/bash\nif [ "$1" = "--noheadings" ]; then echo "/dev/zram0 lzo-rle 512M"; fi\nexit 0\n'
    env = _sandbox(tmp_path, zramctl=busy_zramctl)  # swaps stays empty
    res = _run(env)
    assert res.returncode == 0
    assert "external zram device already configured" in res.stdout
    assert not _unit(tmp_path).exists()


def test_unchanged_unit_inactive_retries_enable(tmp_path):
    """Codex P2: an unchanged unit with NO active zram (failed first enable, or
    an operator disable-without-mask) must retry enable --now — mask is the
    only durable opt-out."""
    env = _sandbox(tmp_path)
    _run(env)  # install; stubbed systemctl never actually starts the device
    restarts_before = _log(tmp_path).count("restart")
    res = _run(env)  # unchanged unit, swaps still empty → retry branch
    assert res.returncode == 0
    assert "restarted (was inactive)" in res.stdout
    assert _log(tmp_path).count("restart") == restarts_before + 1


def test_skip_without_sudo(tmp_path):
    env = _sandbox(tmp_path, sudo=_SUDO_N_FAIL)
    res = _run(env)
    assert res.returncode == 0
    assert "sudo unavailable" in res.stdout
    assert "host_swap_apply" in res.stdout  # manual remedy line
    assert not _unit(tmp_path).exists()


def test_skip_when_masked(tmp_path):
    """`sudo systemctl mask zram-swap.service` is the durable operator opt-out."""
    env = _sandbox(tmp_path)
    res = _run(env, extra_env={"SYSTEMCTL_IS_ENABLED": "masked"})
    assert res.returncode == 0
    assert "operator opt-out" in res.stdout
    assert not _unit(tmp_path).exists()


def test_warn_on_unreadable_meminfo(tmp_path):
    env = _sandbox(tmp_path)
    (tmp_path / "meminfo").write_text("garbage\n")
    res = _run(env)
    assert res.returncode == 0
    assert "__DONE__" in res.stdout
    assert "cannot read MemTotal" in res.stdout
    assert not _unit(tmp_path).exists()


def test_write_failure_warns_and_skips_systemd(tmp_path):
    """A refused privileged write must warn loudly, not claim success."""
    env = _sandbox(tmp_path, sudo=_SUDO_TEE_FAIL)
    res = _run(env)
    assert res.returncode == 0
    assert "__DONE__" in res.stdout
    assert "NOT installed" in res.stdout
    log = _log(tmp_path)
    assert "daemon-reload" not in log
    assert "restart" not in log


# ── remove ──────────────────────────────────────────────────────────────────


def test_remove_cleans_up(tmp_path):
    env = _sandbox(tmp_path)
    _run(env)
    assert _unit(tmp_path).is_file()
    res = _run(env, fn="host_swap_remove")
    assert res.returncode == 0
    assert "__DONE__" in res.stdout
    assert not _unit(tmp_path).exists()
    assert "disable --now zram-swap.service" in _log(tmp_path)


def test_active_but_disabled_restores_boot_persistence(tmp_path):
    """`systemctl unmask` sweeps the wants symlink with the mask (live-E2E
    finding): an active-but-disabled unit must be re-enabled by apply, or zram
    silently doesn't start on the next boot."""
    env = _sandbox(tmp_path)
    _run(env)  # install
    (tmp_path / "swaps").write_text(
        "Filename Type Size Used Priority\n/dev/zram0 partition 4194304 0 100\n"
    )
    res = _run(env, extra_env={"SYSTEMCTL_IS_ENABLED": "disabled"})
    assert res.returncode == 0
    assert "re-enabled for boot" in res.stdout
    assert "enable zram-swap.service" in _log(tmp_path)


def test_active_and_enabled_stays_quiet(tmp_path):
    """Healthy steady state (active + enabled) must not churn systemctl."""
    env = _sandbox(tmp_path)
    _run(env)
    (tmp_path / "swaps").write_text(
        "Filename Type Size Used Priority\n/dev/zram0 partition 4194304 0 100\n"
    )
    before = _log(tmp_path).count("enable zram-swap.service")
    res = _run(env, extra_env={"SYSTEMCTL_IS_ENABLED": "enabled"})
    assert "already in place" in res.stdout and "re-enabled" not in res.stdout
    assert _log(tmp_path).count("enable zram-swap.service") == before


# ── unit location (mask must WORK) + legacy migration ──────────────────────


def test_unit_installed_outside_etc(tmp_path):
    """`systemctl mask` symlinks /etc/systemd/system/<unit> → /dev/null; a unit
    file OCCUPYING that path makes mask refuse (live-E2E finding) — so the unit
    must live in the /usr/local/lib layer, leaving /etc free for the opt-out."""
    env = _sandbox(tmp_path)
    _run(env)
    assert _unit(tmp_path).is_file()
    assert not _legacy_unit(tmp_path).exists()


def test_legacy_etc_unit_migrated(tmp_path):
    """A pre-relocation install has the unit in /etc — it would SHADOW the new
    location by precedence. Apply must remove it and treat the run as changed."""
    env = _sandbox(tmp_path)
    legacy = _legacy_unit(tmp_path)
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("[Unit]\n# old etc-resident unit\n")
    res = _run(env)
    assert res.returncode == 0
    assert "migrated: removed legacy" in res.stdout
    assert not legacy.exists()
    assert _unit(tmp_path).is_file()
    assert "restart zram-swap.service" in _log(tmp_path)  # changed → restarted


def test_legacy_unit_counts_as_ours_for_foreign_guard(tmp_path):
    """Active zram + unit only at the LEGACY path is OUR install mid-migration,
    not an external consumer — the foreign guard must not skip it."""
    env = _sandbox(tmp_path, swaps="/dev/zram0 partition 4194304 0 100\n")
    legacy = _legacy_unit(tmp_path)
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("[Unit]\n# old etc-resident unit\n")
    res = _run(env)
    assert res.returncode == 0
    assert "external zram" not in res.stdout
    assert _unit(tmp_path).is_file()  # migrated + reinstalled
    # The one-time migration still restarts, even with zram swapping: the
    # no-live-resize rule covers an update to an already-installed unit only.
    assert "restart zram-swap.service" in _log(tmp_path)


def test_failed_write_keeps_legacy_unit(tmp_path):
    """Codex P2: never delete the working legacy unit before the replacement
    write has succeeded — a failed write must leave the host protected."""
    env = _sandbox(tmp_path, sudo=_SUDO_TEE_FAIL)
    legacy = _legacy_unit(tmp_path)
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("[Unit]\n# old etc-resident unit\n")
    res = _run(env)
    assert res.returncode == 0
    assert "keeping legacy" in res.stdout
    assert legacy.exists()  # still protected
    assert not _unit(tmp_path).exists()


def test_remove_preserves_mask_symlink(tmp_path):
    """Codex P2: after mask, the /etc path is the operator's /dev/null symlink
    — remove() must not delete it (else the opt-out is silently destroyed)."""
    env = _sandbox(tmp_path)
    _run(env)  # install to the new location
    mask = _legacy_unit(tmp_path)
    mask.parent.mkdir(parents=True, exist_ok=True)
    mask.symlink_to("/dev/null")
    res = _run(env, fn="host_swap_remove")
    assert res.returncode == 0
    assert not _unit(tmp_path).exists()  # our unit removed
    assert mask.is_symlink()  # the operator's mask survives


# ── parse + wiring ──────────────────────────────────────────────────────────


def test_lib_parses_clean():
    res = subprocess.run(["bash", "-n", str(LIB)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_install_guardian_parses_clean():
    res = subprocess.run(["bash", "-n", str(INSTALL_GUARDIAN)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_gateway_parses_clean():
    res = subprocess.run(["bash", "-n", str(GATEWAY)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_install_guardian_wires_the_lib():
    """Fresh installs: install_guardian.sh must source AND call the lib."""
    text = INSTALL_GUARDIAN.read_text()
    assert 'lib/host_swap.sh"' in text
    assert "host_swap_apply" in text


def test_gateway_redeploy_wires_the_lib():
    """Existing installs only ever receive code via the redeploy verb — it must
    invoke the lib (output to stderr, best-effort) or retrofit never happens."""
    text = GATEWAY.read_text()
    assert "host_swap.sh" in text
    assert "host_swap_apply" in text
    # The verb's stdout is a parsed JSON contract — the block must redirect.
    apply_line_idx = text.index("host_swap_apply")
    window = text[apply_line_idx : apply_line_idx + 200]
    assert "1>&2" in window or ">&2" in window


def test_guardian_paths_include_the_lib_everywhere():
    """A host_swap.sh-only change must trigger a redeploy: the trigger list and
    both Python mirrors stay in lockstep."""
    assert "scripts/lib/host_swap.sh" in UPDATE_SH.read_text()
    assert "scripts/lib/host_swap.sh" in WATCHDOG.read_text()
    assert "scripts/lib/host_swap.sh" in DEPLOY_HEALTH.read_text()


# ── per-install cap and no live resize ──────────────────────────────────────

_MEMINFO_64G = "MemTotal:       67108864 kB\nMemFree:        1000000 kB\n"
_ZRAM_ACTIVE = "/dev/zram0 partition 4194300 4194300 100\n"


def _conf(tmp_path, text: str) -> None:
    conf = tmp_path / "etc" / "genesis" / "host-swap.conf"
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(text)


def test_per_install_conf_raises_the_cap(tmp_path):
    env = _sandbox(tmp_path, meminfo=_MEMINFO_64G)  # half = 32768 MiB
    _conf(tmp_path, "# local\ncap_gib = 12\n")
    res = _run(env, fn="_hostswap_size_mib")
    assert res.stdout.splitlines()[0] == "12288"


def test_env_cap_wins_over_the_conf(tmp_path):
    env = _sandbox(tmp_path, meminfo=_MEMINFO_64G)
    _conf(tmp_path, "cap_gib=12\n")
    res = _run(env, fn="_hostswap_size_mib", extra_env={"HOSTSWAP_CAP_GIB": "6"})
    assert res.stdout.splitlines()[0] == "6144"


@pytest.mark.parametrize(
    "text",
    ["cap_gib=0\n", "cap_gib=abc\n", "cap_gib=5000\n", "cap_gib=$(touch {sentinel})\n", "cap=12\n"],
)
def test_a_malformed_conf_falls_back_to_the_default(tmp_path, text):
    # The sentinel is absolute: _run keeps pytest's cwd, so a relative one
    # would land outside tmp_path and the assert below could never fail.
    sentinel = tmp_path / "pwned"
    env = _sandbox(tmp_path, meminfo=_MEMINFO_64G)
    _conf(tmp_path, text.format(sentinel=sentinel))
    res = _run(env, fn="_hostswap_size_mib")
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines()[0] == "4096"
    assert not sentinel.exists()


def test_a_new_size_never_restarts_a_swapping_device(tmp_path):
    """A restart swapoffs the live device: every page it holds comes back in one
    burst. An update is written and enabled, and applies at the next boot."""
    env = _sandbox(tmp_path, meminfo=_MEMINFO_64G)
    _run(env)  # first install, 4096 MiB
    (tmp_path / "swaps").write_text("Filename Type Size Used Priority\n" + _ZRAM_ACTIVE)
    restarts = _log(tmp_path).count("restart")
    enables = _log(tmp_path).count("enable zram-swap.service")
    _conf(tmp_path, "cap_gib=12\n")
    res = _run(env)
    assert res.returncode == 0, res.stderr
    assert "--size 12288MiB" in _unit(tmp_path).read_text()
    assert "applies at next boot" in res.stdout
    assert _log(tmp_path).count("restart") == restarts
    assert _log(tmp_path).count("enable zram-swap.service") == enables + 1
    # A later run before the reboot still reports the pending size, never
    # "already in place" alone while the live device is the old size.
    again = _run(env)
    assert "pending: the active zram device is 4095MiB; 12288MiB applies at next boot" in (
        again.stdout
    )
    assert _log(tmp_path).count("restart") == restarts


def test_a_new_size_restarts_when_no_device_is_swapping(tmp_path):
    env = _sandbox(tmp_path, meminfo=_MEMINFO_64G)
    _run(env)
    restarts = _log(tmp_path).count("restart")
    _conf(tmp_path, "cap_gib=12\n")
    res = _run(env)
    assert "zram swap unit installed" in res.stdout
    assert _log(tmp_path).count("restart") == restarts + 1


def test_an_unreadable_conf_warns_and_uses_the_default(tmp_path):
    env = _sandbox(tmp_path, meminfo=_MEMINFO_64G)
    _conf(tmp_path, "cap_gib=12\n")
    # Stub the read rather than chmod the file: root reads a mode-000 file, so a
    # permission-based test would pass or fail by who runs it.
    _fail_reads_of(tmp_path, "host-swap.conf")
    res = _run(env, fn="_hostswap_size_mib")
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines()[0] == "4096"
    assert "cannot read" in res.stderr


@pytest.mark.parametrize("text", ["cap_gib=12 # raised\n", "cap_gib=0\n", "# nothing\n"])
def test_a_conf_without_a_valid_cap_warns(tmp_path, text):
    env = _sandbox(tmp_path, meminfo=_MEMINFO_64G)
    _conf(tmp_path, text)
    res = _run(env, fn="_hostswap_size_mib")
    assert res.stdout.splitlines()[0] == "4096"
    assert "no valid cap_gib" in res.stderr


def test_a_crlf_conf_line_is_read(tmp_path):
    env = _sandbox(tmp_path, meminfo=_MEMINFO_64G)
    _conf(tmp_path, "cap_gib=12\r\n")
    res = _run(env, fn="_hostswap_size_mib")
    assert res.stdout.splitlines()[0] == "12288"


@pytest.mark.parametrize("value", ["08x", "0", "99999", "-1"])
def test_an_invalid_env_cap_warns_and_falls_back_to_the_conf(tmp_path, value):
    env = _sandbox(tmp_path, meminfo=_MEMINFO_64G)
    _conf(tmp_path, "cap_gib=12\n")
    res = _run(env, fn="_hostswap_size_mib", extra_env={"HOSTSWAP_CAP_GIB": value})
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines()[0] == "12288"
    assert "HOSTSWAP_CAP_GIB" in res.stderr


def test_a_leading_zero_env_cap_is_decimal(tmp_path):
    env = _sandbox(tmp_path, meminfo=_MEMINFO_64G)
    res = _run(env, fn="_hostswap_size_mib", extra_env={"HOSTSWAP_CAP_GIB": "08"})
    assert res.stdout.splitlines()[0] == "8192"


def _fail_reads_of(tmp_path, name: str) -> None:
    """A `cat` stub on the sandbox PATH that fails for any path ending in
    ``name`` and passes everything else to the real cat; the sudo stub runs its
    command as given, so `sudo -n cat` fails the same way."""
    stub = tmp_path / "bin" / "cat"
    stub.write_text(
        "#!/bin/bash\n"
        f'for a in "$@"; do case "$a" in *{name}) exit 1;; esac; done\n'
        'exec /bin/cat "$@"\n'
    )
    stub.chmod(0o755)


def _privileged_only_conf(tmp_path, readable_via_sudo: bool) -> None:
    """Simulate a root-only /etc/genesis: no file is visible at the sandbox path
    (so the unprivileged [[ -e ]] is false), plain `cat` cannot read it, and only
    commands run through the sudo stub see it (`cat` when readable_via_sudo,
    `test -e` always)."""
    hidden = tmp_path / "root-only-host-swap.conf"
    hidden.write_text("cap_gib=12\n")
    serve = f'exec /bin/cat "{hidden}"' if readable_via_sudo else "exit 1"
    cat = tmp_path / "bin" / "cat"
    cat.write_text(
        "#!/bin/bash\n"
        'for a in "$@"; do case "$a" in *genesis/host-swap.conf) '
        f'[ -n "$SUDO_STUB" ] && {serve}; exit 1;; esac; done\n'
        'exec /bin/cat "$@"\n'
    )
    cat.chmod(0o755)
    test_stub = tmp_path / "bin" / "test"
    test_stub.write_text(
        "#!/bin/bash\n"
        'if [ -n "$SUDO_STUB" ] && [ "$1" = "-e" ]; then case "$2" in *genesis/host-swap.conf) exit 0;; esac; fi\n'
        'exec /usr/bin/test "$@"\n'
    )
    test_stub.chmod(0o755)
    sudo = tmp_path / "bin" / "sudo"
    sudo.write_text('#!/bin/bash\n[ "$1" = "-n" ] && shift\nSUDO_STUB=1 exec "$@"\n')
    sudo.chmod(0o755)


def test_a_conf_hidden_from_the_unprivileged_user_is_still_read(tmp_path):
    """A root-only /etc/genesis hides the conf from an unprivileged existence
    check; the privileged read must still find the cap (Codex P2, PR 5276).
    Fails on a lib that gates the read on [[ -e ]]."""
    env = _sandbox(tmp_path, meminfo=_MEMINFO_64G)
    _privileged_only_conf(tmp_path, readable_via_sudo=True)
    res = _run(env, fn="_hostswap_size_mib")
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines()[0] == "12288", res.stderr
    assert "WARNING" not in res.stderr


def test_a_conf_only_root_can_see_but_not_read_warns(tmp_path):
    """Both reads fail but sudo sees the file: say so instead of treating it as
    absent. Fails if the privileged existence check is dropped."""
    env = _sandbox(tmp_path, meminfo=_MEMINFO_64G)
    _privileged_only_conf(tmp_path, readable_via_sudo=False)
    res = _run(env, fn="_hostswap_size_mib")
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines()[0] == "4096"
    assert "cannot read" in res.stderr


def test_an_absent_conf_is_silent(tmp_path):
    env = _sandbox(tmp_path, meminfo=_MEMINFO_64G)
    res = _run(env, fn="_hostswap_size_mib")
    assert res.stdout.splitlines()[0] == "4096"
    assert "WARNING" not in res.stderr
