"""Behavioral tests for network resilience (scripts/lib/network_resilience.sh
and scripts/systemd/genesis-network-watchdog.sh).

Both are driven from the REAL shipped files with stubbed
``sudo``/``systemctl``/``networkctl``/``ip`` on PATH plus NETRES_*/NETWD_*
overrides, so the logic under test is the shipped code: adaptive
KeepConfiguration drop-in + watchdog install (idempotent, graceful degradation
without systemd/networkd/networkctl/sudo), and the watchdog's detect→heal
decision (grace window, rate limit, telemetry).
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
LIB = REPO_ROOT / "scripts" / "lib" / "network_resilience.sh"
WATCHDOG = REPO_ROOT / "scripts" / "systemd" / "genesis-network-watchdog.sh"
BOOTSTRAP = REPO_ROOT / "scripts" / "bootstrap.sh"
UPDATE = REPO_ROOT / "scripts" / "update.sh"


def _stamped(body: str) -> str:
    """What scripts/lib/managed_units.py stamp writes for <body>."""
    body = body.rstrip("\n") + "\n"
    digest = hashlib.sha256(body.encode()).hexdigest()
    return body + f"# genesis-managed v1 sha256={digest}\n"


# ── stubs for the lib (network_resilience_apply) ──────────────────────────────

_SUDO_STUB = """#!/bin/bash
if [ "$1" = "-n" ] && [ "$2" = "true" ]; then exit "${SUDO_N_RC:-0}"; fi
exec "$@"
"""

_SYSTEMCTL_STUB = """#!/bin/bash
# Stateful stub for genesis-network-watchdog.timer, modelling real systemd:
# `enable`->enabled, `start`->active, mask (unit path = /dev/null symlink) ->
# enable/start fail until `unmask`. is-enabled echoes the real state string
# (enabled / enabled-runtime / disabled / masked); is-active/is-enabled are
# keyed on the UNIT ($2) and SILENT (never log — a probe must not churn). Tests
# drive state via the .timer{started,enabled,enabledruntime} files, the /dev/null
# symlink, or WATCHDOG_TIMER_ACTIVE_RC. systemd-networkd keeps the NETWORKD_* vars.
_b="${SYSTEMCTL_LOG%.log}"
_T=genesis-network-watchdog.timer
_TU="${NETRES_ETC_ROOT:-/nonexistent}/systemd/system/$_T"
_masked() { [ -L "$_TU" ]; }                   # persistent mask: /etc unit path is a /dev/null symlink
_rmasked() { [ -f "$_b.timermaskruntime" ]; }  # runtime mask (`mask --runtime`): /run shadow, modeled as a flag
# The Tailscale watchdog timer is a second, independent stateful unit
# (.tstimer{started,enabled}; a persistent mask is its /dev/null symlink). The
# `cat tailscaled.service` probe is silent; TAILSCALED_CAT_RC=0 models a host
# with tailscaled, and the default (1) a host without it.
_TS=genesis-tailscale-watchdog.timer
_TSU="${NETRES_ETC_ROOT:-/nonexistent}/systemd/system/$_TS"
# Its service can be masked too (a /dev/null symlink); otherwise it is static.
_TSSU="${NETRES_ETC_ROOT:-/nonexistent}/systemd/system/genesis-tailscale-watchdog.service"
if [ "$1" = "cat" ]; then exit "${TAILSCALED_CAT_RC:-1}"; fi
if [ "$1" = "is-enabled" ] && [ "$2" = "genesis-tailscale-watchdog.service" ]; then
    [ -L "$_TSSU" ] && { printf 'masked'; exit 1; }
    printf 'static'; exit 0
fi
if [ "$2" = "$_TS" ]; then
    case "$1" in
        is-active) { [ -L "$_TSU" ] || [ ! -f "$_b.tstimerstarted" ]; } && exit 3 || exit 0 ;;
        is-enabled)
            [ -L "$_TSU" ] && { printf 'masked'; exit 1; }
            [ -f "$_b.tstimerenabled" ] && { printf 'enabled'; exit 0; }
            printf 'disabled'; exit 1 ;;
        enable|start)
            echo "$@" >> "$SYSTEMCTL_LOG"
            [ -L "$_TSU" ] && exit 1
            [ "$1" = enable ] && : > "$_b.tstimerenabled" || : > "$_b.tstimerstarted"
            exit 0 ;;
    esac
fi
if [ "$1" = "is-active" ]; then
    if [ "$2" = "$_T" ]; then
        [ -n "${WATCHDOG_TIMER_ACTIVE_RC:-}" ] && exit "$WATCHDOG_TIMER_ACTIVE_RC"
        { _masked || _rmasked || [ ! -f "$_b.timerstarted" ]; } && exit 3 || exit 0
    fi
    exit "${NETWORKD_ACTIVE_RC:-0}"
fi
if [ "$1" = "is-enabled" ]; then
    if [ "$2" = "$_T" ]; then
        _masked && { printf 'masked'; exit 1; }
        _rmasked && { printf 'masked-runtime'; exit 1; }
        [ -f "$_b.timerenabled" ] && { printf 'enabled'; exit 0; }
        [ -f "$_b.timerenabledruntime" ] && { printf 'enabled-runtime'; exit 0; }
        printf 'disabled'; exit 1
    fi
    printf '%s' "${NETWORKD_ENABLED-enabled}"; exit 0
fi
if [ "$1" = "unmask" ]; then _masked && rm -f "$_TU"; rm -f "$_b.timermaskruntime"; fi  # clears both variants
if [ "$1" = "enable" ] && [ "$2" = "$_T" ]; then
    { _masked || _rmasked; } && { echo "$@" >> "$SYSTEMCTL_LOG"; exit 1; }
    : > "$_b.timerenabled"
fi
if [ "$1" = "start" ] && [ "$2" = "$_T" ]; then
    { _masked || _rmasked; } && { echo "$@" >> "$SYSTEMCTL_LOG"; exit 1; }
    : > "$_b.timerstarted"
fi
echo "$@" >> "$SYSTEMCTL_LOG"
exit 0
"""

# NB: stubs never embed JSON (or any `}`) in a bash ${VAR-default} — the `}`
# prematurely closes the parameter expansion. Complex/default values are set
# from Python (proper quoting) into the env; stubs just echo the env var.
_NETWORKCTL_STUB = """#!/bin/bash
case "$1" in
    status) printf 'Network File: %s\\n' "${NETFILE:-/run/systemd/network/10-netplan-eth0.network}" ;;
    reload) echo "reload" >> "$SYSTEMCTL_LOG" ;;
esac
exit 0
"""

_IP_STUB = """#!/bin/bash
printf '%s' "${IP_ROUTE_OUT:-}"
"""


def _stage(tmp_path: Path) -> dict:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("sudo", _SUDO_STUB),
        ("systemctl", _SYSTEMCTL_STUB),
        ("networkctl", _NETWORKCTL_STUB),
        ("ip", _IP_STUB),
    ):
        stub = bin_dir / name
        stub.write_text(body)
        stub.chmod(0o755)
    return {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "SYSTEMCTL_LOG": str(tmp_path / "systemctl.log"),
        "NETRES_ETC_ROOT": str(tmp_path / "etc"),
        "NETRES_SYSTEMD_RUNTIME_DIR": "/run/systemd/system",
        "NETRES_LIBEXEC_DIR": str(tmp_path / "libexec"),
        "NETRES_WATCHDOG_SRC": str(WATCHDOG),
        "IP_ROUTE_OUT": json.dumps([{"dev": "eth0"}]),
    }


def _run_apply(env_overlay: dict) -> subprocess.CompletedProcess:
    # Absolute bash path so the child never needs PATH to find its shell — lets a
    # test restrict PATH to the stub dir alone (e.g. to hide the real networkctl).
    return subprocess.run(
        ["/bin/bash", "-c", f'set -euo pipefail; source "{LIB}"; network_resilience_apply'],
        capture_output=True,
        text=True,
        timeout=30,
        env={"HOME": env_overlay.get("NETRES_ETC_ROOT", "/tmp"), **env_overlay},
    )


@pytest.mark.parametrize("partial", [False, True])
def test_failed_metadata_migration_does_not_claim_network_configuration_applied(tmp_path, partial):
    env = _stage(tmp_path)
    assert _run_apply(env).returncode == 0
    target = _paths(env)["keepconf"]
    original = target.read_text().split("# genesis-managed v1 sha256=", 1)[0].encode()
    target.write_bytes(original)
    log = Path(env["SYSTEMCTL_LOG"])
    log.write_text("")
    fault = 'head -c 7 > "$2"; ' if partial else ""
    sudo = tmp_path / "bin/sudo"
    sudo.write_text(
        _SUDO_STUB.replace(
            'exec "$@"',
            f'if [ "$1" = tee ] && [[ "$2" == */genesis-keep-config.conf ]]; then {fault}exit 1; fi\nexec "$@"',
        )
    )
    result = _run_apply(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert ("NOT fully applied" in result.stdout) == partial
    assert target.read_bytes() == (original[:7] if partial else original)
    assert "reload" not in log.read_text().splitlines()


def _paths(env: dict) -> dict[str, Path]:
    etc = Path(env["NETRES_ETC_ROOT"])
    libexec = Path(env["NETRES_LIBEXEC_DIR"])
    return {
        "keepconf": etc / "systemd/network/10-netplan-eth0.network.d/genesis-keep-config.conf",
        "service": etc / "systemd/system/genesis-network-watchdog.service",
        "timer": etc / "systemd/system/genesis-network-watchdog.timer",
        "script": libexec / "network-watchdog.sh",
    }


def test_fresh_apply_writes_dropin_units_and_reloads(tmp_path):
    env = _stage(tmp_path)
    result = _run_apply(env)
    assert result.returncode == 0, result.stderr
    assert "Network resilience applied" in result.stdout

    p = _paths(env)
    # KeepConfiguration=true (superset of dhcp) — not =dhcp, not a percentage.
    assert p["keepconf"].read_text() == _stamped("[Network]\nKeepConfiguration=true\n")
    assert p["timer"].exists()
    # ExecStart tracks the (overridden) install dir, not a hardcoded path.
    service = p["service"].read_text()
    assert "Type=oneshot" in service
    assert f"ExecStart={p['script']}" in service
    assert p["script"].read_text() == WATCHDOG.read_text()

    calls = Path(env["SYSTEMCTL_LOG"]).read_text()
    assert "reload" in calls  # networkctl reload for the drop-in
    assert "daemon-reload" in calls
    assert "enable genesis-network-watchdog.timer" in calls
    assert "start genesis-network-watchdog.timer" in calls


def test_second_run_is_a_noop(tmp_path):
    """A re-run with a HEALTHY (active) timer stays churn-free: the self-heal
    probe (`is-active`) is silent, so no reload/enable/start is logged. NR1's
    self-heal must not turn a healthy re-run into churn."""
    env = _stage(tmp_path)
    _run_apply(env)  # fresh install: timer written + started → now active
    Path(env["SYSTEMCTL_LOG"]).write_text("")

    result = _run_apply(env)
    assert result.returncode == 0
    assert "already in place" in result.stdout
    # The silent is-active probe finds the timer active → no reload/enable/start.
    assert Path(env["SYSTEMCTL_LOG"]).read_text() == ""


def test_second_run_heals_disabled_timer(tmp_path):
    """NR1 + Codex P2: an active-but-DISABLED timer (e.g. `systemctl disable`
    without --now — won't persist across reboot) must heal, even though
    `is-active` alone would report it fine. The self-heal probes enablement too."""
    env = _stage(tmp_path)
    _run_apply(env)  # fresh install: active + enabled
    Path(env["SYSTEMCTL_LOG"]).write_text("")

    Path(env["SYSTEMCTL_LOG"][:-4] + ".timerenabled").unlink()  # externally disabled
    result = _run_apply(env)
    assert result.returncode == 0, result.stderr
    calls = Path(env["SYSTEMCTL_LOG"]).read_text()
    assert "enable genesis-network-watchdog.timer" in calls  # re-enabled for persistence
    assert "re-enabled a stopped/disabled watchdog timer" in result.stdout


def test_masked_timer_unit_is_recreated_before_enable(tmp_path):
    """Codex P2: a masked timer's unit path is a symlink to /dev/null, and the
    unit writes use `tee` (which follows the symlink). The self-heal must UNMASK
    (remove the symlink) BEFORE rewriting the unit — else the write goes to
    /dev/null and enable has no unit file. After apply the unit must be a REAL
    file (not the symlink), unmask must precede enable, and the heal must NOT
    report failure."""
    env = _stage(tmp_path)
    _run_apply(env)  # fresh: real unit files + active/enabled
    timer = _paths(env)["timer"]
    assert not timer.is_symlink()  # sanity: fresh install wrote a real file

    # Simulate `systemctl mask`: the unit path becomes a /dev/null symlink, and
    # the unit is thereby stopped + disabled.
    timer.unlink()
    timer.symlink_to("/dev/null")
    base = env["SYSTEMCTL_LOG"][:-4]
    Path(base + ".timerstarted").unlink(missing_ok=True)
    Path(base + ".timerenabled").unlink(missing_ok=True)
    Path(env["SYSTEMCTL_LOG"]).write_text("")

    result = _run_apply(env)
    assert result.returncode == 0, result.stderr
    # Unmasked + rewritten as a real file (the write did NOT go to /dev/null).
    assert not timer.is_symlink(), "masked unit must be unmasked+rewritten as a real file"
    assert "[Timer]" in timer.read_text()
    calls = Path(env["SYSTEMCTL_LOG"]).read_text()
    assert "unmask genesis-network-watchdog.timer" in calls
    assert calls.index("unmask") < calls.index("enable genesis-network-watchdog.timer")
    assert "could not be re-enabled" not in result.stdout  # genuinely healed


def test_runtime_enabled_timer_is_re_enabled_persistently(tmp_path):
    """Codex P2: `enabled-runtime` (systemctl enable --runtime) is transient — it
    lives under /run and vanishes on reboot, yet `is-enabled` exits 0 for it. An
    exit-code check would wrongly treat it as persistent and skip enable; the heal
    keys on stdout == exactly 'enabled', so a runtime-only enablement re-enables
    persistently."""
    env = _stage(tmp_path)
    _run_apply(env)  # fresh: persistently enabled + active
    Path(env["SYSTEMCTL_LOG"]).write_text("")

    base = env["SYSTEMCTL_LOG"][:-4]
    Path(base + ".timerenabled").unlink(missing_ok=True)  # not persistently enabled …
    Path(base + ".timerenabledruntime").write_text("")  # … only transiently enabled
    result = _run_apply(env)
    assert result.returncode == 0, result.stderr
    calls = Path(env["SYSTEMCTL_LOG"]).read_text()
    assert "enable genesis-network-watchdog.timer" in calls  # re-enabled persistently
    assert "could not be re-enabled" not in result.stdout  # and it took


def test_runtime_masked_timer_is_unmasked_and_healed(tmp_path):
    """Codex P2: `mask --runtime` reports is-enabled 'masked-runtime' (a /run
    shadow), not 'masked'. The unmask guard must match BOTH variants, else a
    runtime-masked timer is never unmasked and the heal fails until reboot."""
    env = _stage(tmp_path)
    _run_apply(env)
    Path(env["SYSTEMCTL_LOG"]).write_text("")

    base = env["SYSTEMCTL_LOG"][:-4]
    Path(base + ".timermaskruntime").write_text("")  # `systemctl mask --runtime`
    Path(base + ".timerstarted").unlink(missing_ok=True)
    Path(base + ".timerenabled").unlink(missing_ok=True)
    result = _run_apply(env)
    assert result.returncode == 0, result.stderr
    calls = Path(env["SYSTEMCTL_LOG"]).read_text()
    assert "unmask genesis-network-watchdog.timer" in calls  # runtime mask detected + cleared
    assert "enable genesis-network-watchdog.timer" in calls
    assert calls.index("unmask") < calls.index("enable genesis-network-watchdog.timer")
    assert "could not be re-enabled" not in result.stdout  # genuinely healed


def test_unhealable_timer_reports_failure_not_false_heal(tmp_path):
    """code-reviewer SHOULD-FIX: if enable/start don't take (broken/permanently
    down unit), the heal must VERIFY and report failure — never a false
    're-enabled' success on a state that's still broken."""
    env = _stage(tmp_path)
    _run_apply(env)
    Path(env["SYSTEMCTL_LOG"]).write_text("")

    env["WATCHDOG_TIMER_ACTIVE_RC"] = "3"  # stays down through the post-heal verify
    result = _run_apply(env)
    assert result.returncode == 0, result.stderr
    assert "could not be re-enabled" in result.stdout  # honest WARNING
    assert "re-enabled a stopped/disabled watchdog timer" not in result.stdout
    assert "NOT fully applied" in result.stdout  # routed to the _NETRES_FAILED path


def test_no_systemd_skips_cleanly(tmp_path):
    env = _stage(tmp_path)
    env["NETRES_SYSTEMD_RUNTIME_DIR"] = str(tmp_path / "does-not-exist")
    result = _run_apply(env)
    assert result.returncode == 0
    assert "not a systemd system" in result.stdout
    assert not _paths(env)["keepconf"].exists()


def test_no_networkctl_skips_cleanly(tmp_path):
    env = _stage(tmp_path)
    bin_dir = Path(env["PATH"].split(":")[0])
    (bin_dir / "networkctl").unlink()
    # Restrict PATH to the stub dir ONLY, so `command -v networkctl` cannot fall
    # through to the host's real /usr/bin/networkctl. The networkctl guard runs
    # before any external binary is needed, so the stub dir alone is sufficient.
    env["PATH"] = str(bin_dir)
    result = _run_apply(env)
    assert result.returncode == 0
    assert "networkctl not present" in result.stdout
    assert not _paths(env)["keepconf"].exists()


def test_networkd_disabled_and_inactive_skips_cleanly(tmp_path):
    # Genuine other-manager host: networkd inactive AND not enabled -> skip.
    env = _stage(tmp_path)
    env["NETWORKD_ACTIVE_RC"] = "1"
    env["NETWORKD_ENABLED"] = "disabled"
    result = _run_apply(env)
    assert result.returncode == 0
    assert "not active or enabled" in result.stdout
    assert not _paths(env)["keepconf"].exists()


def test_networkd_inactive_but_enabled_still_installs_watchdog(tmp_path):
    # The crashed-but-ours case: networkd is inactive (exactly what the watchdog
    # heals) yet enabled — must NOT be skipped, or the machine that most needs
    # the watchdog never gets it (Codex P2).
    env = _stage(tmp_path)
    env["NETWORKD_ACTIVE_RC"] = "1"
    env["NETWORKD_ENABLED"] = "enabled"
    result = _run_apply(env)
    assert result.returncode == 0
    assert "not active or enabled" not in result.stdout
    assert _paths(env)["timer"].exists()


def test_no_noninteractive_sudo_skips_with_remediation(tmp_path):
    env = _stage(tmp_path)
    env["SUDO_N_RC"] = "1"
    result = _run_apply(env)
    assert result.returncode == 0
    assert "sudo unavailable" in result.stdout
    assert "network_resilience_apply" in result.stdout
    assert not _paths(env)["keepconf"].exists()


def test_no_default_route_skips_keepconfig_but_installs_watchdog(tmp_path):
    env = _stage(tmp_path)
    env["IP_ROUTE_OUT"] = "[]"  # no IPv4 default route
    result = _run_apply(env)
    assert result.returncode == 0
    assert "no IPv4 default route" in result.stdout
    p = _paths(env)
    assert not p["keepconf"].exists()  # nothing to protect
    assert p["timer"].exists()  # watchdog still worthwhile


def test_unresolved_network_file_skips_keepconfig_but_installs_watchdog(tmp_path):
    env = _stage(tmp_path)
    env["NETFILE"] = "n/a"  # link has no governing .network unit
    result = _run_apply(env)
    assert result.returncode == 0
    assert "no .network unit resolved" in result.stdout
    p = _paths(env)
    assert not p["keepconf"].exists()
    assert p["timer"].exists()


def test_watchdog_source_missing_warns_but_keepconfig_still_applies(tmp_path):
    env = _stage(tmp_path)
    env["NETRES_WATCHDOG_SRC"] = str(tmp_path / "no-such-watchdog.sh")
    result = _run_apply(env)
    assert result.returncode == 0
    assert "watchdog source missing" in result.stdout
    assert "NOT fully applied" in result.stdout
    p = _paths(env)
    assert p["keepconf"].exists()  # Part A independent of Part B
    assert not p["script"].exists()


def test_failed_write_warns_instead_of_claiming_already_in_place(tmp_path):
    env = _stage(tmp_path)
    etc = Path(env["NETRES_ETC_ROOT"])
    etc.mkdir()
    etc.chmod(0o555)  # unwritable -> tee fails
    try:
        result = _run_apply(env)
    finally:
        etc.chmod(0o755)
    assert result.returncode == 0
    assert "could not write" in result.stdout
    assert "already in place" not in result.stdout


def test_keepconfig_is_true_not_dhcp_or_percentage(tmp_path):
    # Guards the deliberate choice: =true is the netplan `critical: true`
    # superset (retains DHCP + static/foreign), delivering both hand-applied
    # protections through one mechanism.
    env = _stage(tmp_path)
    _run_apply(env)
    body = _paths(env)["keepconf"].read_text()
    assert "KeepConfiguration=true" in body
    assert "=dhcp" not in body


def test_bootstrap_wires_the_lib():
    text = BOOTSTRAP.read_text()
    assert 'source "$SCRIPT_DIR/lib/network_resilience.sh"' in text
    assert "network_resilience_apply" in text


def test_update_sh_wires_the_lib_visibly():
    text = UPDATE.read_text()
    assert "lib/network_resilience.sh" in text
    assert text.count("network_resilience_apply") >= 1


# ── stubs + harness for the watchdog script (detect→heal) ─────────────────────

_WD_SYSTEMCTL_STUB = """#!/bin/bash
case "$1" in
    is-enabled) printf '%s' "${WD_ENABLED-enabled}" ;;
    is-active)  printf '%s' "${WD_ACTIVE-active}" ;;
    show)       printf '@%s' "${WD_START_EPOCH-0}" ;;
    restart)    echo "restart $2" >> "$WD_RESTART_LOG"; exit "${WD_RESTART_RC:-0}" ;;
esac
exit 0
"""

_WD_NETWORKCTL_STUB = """#!/bin/bash
# only `--json=short list` is used
printf '%s' "${WD_LINKS_JSON:-}"
"""

_WD_IP_STUB = """#!/bin/bash
# `ip route show default`
printf '%s' "${WD_ROUTE_OUT:-}"
"""


def _stage_wd(tmp_path: Path) -> dict:
    bin_dir = tmp_path / "wdbin"
    bin_dir.mkdir()
    (bin_dir / "networkctl").write_text(_WD_NETWORKCTL_STUB)
    (bin_dir / "ip").write_text(_WD_IP_STUB)
    sysctl = bin_dir / "sysctl-stub"
    sysctl.write_text(_WD_SYSTEMCTL_STUB)
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    return {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "NETWD_SYSTEMCTL": str(sysctl),
        "NETWD_STATE_FILE": str(tmp_path / "state.json"),
        "NETWD_STAMP_FILE": str(tmp_path / "stamp"),
        "NETWD_NOW": "100000",
        "NETWD_RATE_LIMIT_SEC": "600",
        "NETWD_GRACE_SEC": "120",
        "WD_RESTART_LOG": str(tmp_path / "restart.log"),
        # Healthy defaults (Python-quoted, no JSON-in-bash-default); individual
        # tests override these to drive each trigger.
        "WD_LINKS_JSON": json.dumps(
            {"Interfaces": [{"Name": "eth0", "AdministrativeState": "configured"}]}
        ),
        "WD_ROUTE_OUT": "default via 10.0.0.1 dev eth0",
    }


def _run_wd(env_overlay: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(WATCHDOG)],
        capture_output=True,
        text=True,
        timeout=30,
        env={"HOME": "/tmp", **env_overlay},
    )


def _restarted(env: dict) -> bool:
    log = Path(env["WD_RESTART_LOG"])
    return log.exists() and "systemd-networkd" in log.read_text()


def _state(env: dict) -> dict:
    return json.loads(Path(env["NETWD_STATE_FILE"]).read_text())


def test_watchdog_healthy_does_not_restart(tmp_path):
    env = _stage_wd(tmp_path)  # active, route present, no failed link
    result = _run_wd(env)
    assert result.returncode == 0
    assert not _restarted(env)
    st = _state(env)
    assert st["last_action"] == "none"
    assert st["heal_count"] == 0
    assert st["last_check"] == 100000


def test_watchdog_failed_link_heals(tmp_path):
    env = _stage_wd(tmp_path)
    env["WD_LINKS_JSON"] = json.dumps(
        {"Interfaces": [{"Name": "eth0", "AdministrativeState": "failed"}]}
    )
    result = _run_wd(env)
    assert result.returncode == 0
    assert _restarted(env)
    st = _state(env)
    assert st["last_action"] == "healed"
    assert st["heal_count"] == 1
    assert st["last_trigger"] == "failed-link:eth0"


def test_watchdog_networkd_inactive_heals(tmp_path):
    env = _stage_wd(tmp_path)
    env["WD_ACTIVE"] = "inactive"
    _run_wd(env)
    assert _restarted(env)
    assert _state(env)["last_trigger"] == "networkd-inactive"


def test_watchdog_masked_never_heals(tmp_path):
    env = _stage_wd(tmp_path)
    env["WD_ENABLED"] = "masked"
    env["WD_ACTIVE"] = "inactive"  # even though inactive, mask = operator intent
    _run_wd(env)
    assert not _restarted(env)
    assert _state(env)["last_action"] == "none"


def test_watchdog_no_default_route_heals(tmp_path):
    env = _stage_wd(tmp_path)
    env["WD_ROUTE_OUT"] = ""  # no default route
    _run_wd(env)
    assert _restarted(env)
    assert _state(env)["last_trigger"] == "no-default-route"


def test_watchdog_grace_window_suppresses_heal(tmp_path):
    env = _stage_wd(tmp_path)
    env["WD_LINKS_JSON"] = json.dumps(
        {"Interfaces": [{"Name": "eth0", "AdministrativeState": "failed"}]}
    )
    env["WD_START_EPOCH"] = "99950"  # started 50s ago < 120s grace
    _run_wd(env)
    assert not _restarted(env)  # settling, don't fight it
    assert _state(env)["last_action"] == "none"


def test_watchdog_rate_limit_suppresses_repeat_heal(tmp_path):
    env = _stage_wd(tmp_path)
    env["WD_LINKS_JSON"] = json.dumps(
        {"Interfaces": [{"Name": "eth0", "AdministrativeState": "failed"}]}
    )
    Path(env["NETWD_STAMP_FILE"]).write_text("99500")  # healed 500s ago < 600s
    _run_wd(env)
    assert not _restarted(env)
    st = _state(env)
    assert st["last_action"] == "ratelimited"
    assert st["last_trigger"] == "failed-link:eth0"  # trigger recorded even so


def test_watchdog_failed_restart_not_recorded_as_healed(tmp_path):
    # A restart that exits nonzero must NOT claim a heal or arm the rate limit
    # (Codex P2): telemetry says restart-failed, heal_count stays 0, and no
    # stamp is written so the next tick retries.
    env = _stage_wd(tmp_path)
    env["WD_ACTIVE"] = "inactive"
    env["WD_RESTART_RC"] = "1"
    result = _run_wd(env)
    assert result.returncode != 0  # surfaces as a failed oneshot unit
    assert _restarted(env)  # it DID attempt the restart
    st = _state(env)
    assert st["last_action"] == "restart-failed"
    assert st["heal_count"] == 0
    assert not Path(env["NETWD_STAMP_FILE"]).exists()  # rate limit not armed


def test_watchdog_heal_count_accumulates_across_runs(tmp_path):
    env = _stage_wd(tmp_path)
    env["WD_ACTIVE"] = "inactive"
    _run_wd(env)
    assert _state(env)["heal_count"] == 1
    # second heal must clear the rate-limit window (advance NOW past it)
    env["NETWD_NOW"] = "101000"  # 1000s later > 600s rate limit
    _run_wd(env)
    assert _state(env)["heal_count"] == 2


def test_watchdog_state_file_is_world_readable(tmp_path):
    env = _stage_wd(tmp_path)
    _run_wd(env)
    mode = Path(env["NETWD_STATE_FILE"]).stat().st_mode & 0o777
    assert mode & 0o044  # infra collector reads it non-root


# ── Part C: the Tailscale watchdog installer ─────────────────────────────────

TS_WATCHDOG = REPO_ROOT / "scripts" / "systemd" / "genesis-tailscale-watchdog.py"


def _ts_paths(env: dict) -> dict[str, Path]:
    etc = Path(env["NETRES_ETC_ROOT"]) / "systemd/system"
    return {
        "service": etc / "genesis-tailscale-watchdog.service",
        "timer": etc / "genesis-tailscale-watchdog.timer",
        "script": Path(env["NETRES_LIBEXEC_DIR"]) / "tailscale-watchdog.py",
    }


def test_tailscale_watchdog_installs_where_tailscaled_exists(tmp_path):
    env = {**_stage(tmp_path), "TAILSCALED_CAT_RC": "0"}
    result = _run_apply(env)
    assert result.returncode == 0, result.stderr
    p = _ts_paths(env)
    assert p["script"].read_text() == TS_WATCHDOG.read_text()
    service = p["service"].read_text()
    assert "Type=oneshot" in service
    # The host's Python, never the venv; and a bound on a hung run.
    assert f"ExecStart=/usr/bin/python3 {p['script']}" in service
    assert "TimeoutStartSec=65min" in service
    assert (
        "Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" in service
    )
    assert "OnUnitActiveSec=2min" in p["timer"].read_text()
    calls = Path(env["SYSTEMCTL_LOG"]).read_text()
    assert f"Tailscale watchdog installed ({p['script']})." in result.stdout
    assert "Tailscale watchdog NOT fully installed" not in result.stdout
    assert "enable genesis-tailscale-watchdog.timer" in calls
    assert "start genesis-tailscale-watchdog.timer" in calls


def test_tailscale_watchdog_rerun_is_churn_free(tmp_path):
    env = {**_stage(tmp_path), "TAILSCALED_CAT_RC": "0"}
    _run_apply(env)
    Path(env["SYSTEMCTL_LOG"]).write_text("")
    result = _run_apply(env)
    assert result.returncode == 0
    assert "already in place" in result.stdout
    assert Path(env["SYSTEMCTL_LOG"]).read_text() == ""


def test_tailscale_watchdog_skipped_without_tailscaled(tmp_path):
    env = _stage(tmp_path)  # TAILSCALED_CAT_RC unset: no tailscaled unit
    result = _run_apply(env)
    assert result.returncode == 0
    assert "no tailscaled unit" in result.stdout
    assert not any(p.exists() for p in _ts_paths(env).values())
    assert "tailscale" not in Path(env["SYSTEMCTL_LOG"]).read_text()


def test_tailscale_watchdog_installs_without_networkd(tmp_path):
    """It does not depend on networkd: a host whose network manager is not
    networkd still gets it, though the networkd parts are skipped."""
    env = {
        **_stage(tmp_path),
        "TAILSCALED_CAT_RC": "0",
        "NETWORKD_ACTIVE_RC": "3",
        "NETWORKD_ENABLED": "disabled",
    }
    result = _run_apply(env)
    assert result.returncode == 0
    assert "not this host's network manager" in result.stdout
    assert _ts_paths(env)["timer"].exists()
    assert not _paths(env)["timer"].exists()


def test_a_masked_tailscale_timer_is_the_operators_off_switch(tmp_path):
    env = {**_stage(tmp_path), "TAILSCALED_CAT_RC": "0"}
    p = _ts_paths(env)
    p["timer"].parent.mkdir(parents=True)
    p["timer"].symlink_to("/dev/null")
    result = _run_apply(env)
    assert result.returncode == 0
    assert "masked (operator off switch)" in result.stdout
    assert p["timer"].is_symlink()  # never unmasked or rewritten
    assert not p["script"].exists()
    assert "tailscale" not in Path(env["SYSTEMCTL_LOG"]).read_text()


def test_tailscale_watchdog_not_installed_without_a_usable_python(tmp_path):
    env = {**_stage(tmp_path), "TAILSCALED_CAT_RC": "0", "NETRES_PYTHON": "/bin/false"}
    result = _run_apply(env)
    assert result.returncode == 0
    assert "needs /bin/false (3.8+)" in result.stdout
    assert "NOT fully applied" in result.stdout
    assert not _ts_paths(env)["script"].exists()


def _fail_tailscale_tee(env: dict, *paths: Path) -> None:
    """Fail sudo tee after a partial write to the named owned destinations."""
    sudo = Path(env["PATH"].split(":")[0]) / "sudo"
    targets = "|".join(f'"{path}"' for path in paths)
    hook = (
        f'if [ "$1" = "tee" ]; then case "$2" in {targets}) '
        'head -c 7 > "$2" 2>/dev/null; exit 1 ;; esac; fi\n'
        'exec "$@"'
    )
    sudo.write_text(_SUDO_STUB.replace('exec "$@"', hook))
    sudo.chmod(0o755)


def _fail_tailscale_inspect(env: dict, path: Path) -> None:
    """Make genesis_etc_put's kind probe for one owned destination fail."""
    sudo = Path(env["PATH"].split(":")[0]) / "sudo"
    hook = (
        f'if [ "$1" = "/bin/sh" ] && [ "$5" = "{path}" ]; then exit 1; fi\n'
        'exec "$@"'
    )
    sudo.write_text(_SUDO_STUB.replace('exec "$@"', hook))
    sudo.chmod(0o755)


@pytest.mark.parametrize("component", ["script", "service", "timer"])
def test_tailscale_watchdog_partial_failure_does_not_claim_installed(tmp_path, component):
    env = {**_stage(tmp_path), "TAILSCALED_CAT_RC": "0"}
    p = _ts_paths(env)
    _fail_tailscale_tee(env, p[component])
    result = _run_apply(env)
    assert result.returncode == 0, result.stderr
    assert "Tailscale watchdog installed" not in result.stdout
    assert "Tailscale watchdog NOT fully installed" in result.stdout
    assert "NOT fully applied" in result.stdout
    for name, path in p.items():
        if name != component:
            assert path.exists(), name


def test_tailscale_watchdog_all_three_write_failures_do_not_claim_installed(tmp_path):
    env = {**_stage(tmp_path), "TAILSCALED_CAT_RC": "0"}
    p = _ts_paths(env)
    _fail_tailscale_tee(env, *p.values())
    result = _run_apply(env)
    assert result.returncode == 0, result.stderr
    assert "Tailscale watchdog installed" not in result.stdout
    assert "Tailscale watchdog NOT fully installed" not in result.stdout
    assert "NOT fully applied" in result.stdout


def test_tailscale_watchdog_symlinked_helper_qualifies_installed_message(tmp_path):
    env = {**_stage(tmp_path), "TAILSCALED_CAT_RC": "0"}
    p = _ts_paths(env)
    p["script"].parent.mkdir(parents=True)
    target = tmp_path / "helper-target"
    target.write_text("keep")
    p["script"].symlink_to(target)
    result = _run_apply(env)
    assert result.returncode == 0, result.stderr
    assert "Tailscale watchdog installed" not in result.stdout
    assert "Tailscale watchdog NOT fully installed" in result.stdout
    assert p["script"].is_symlink()
    assert target.read_text() == "keep"
    assert p["service"].exists() and p["timer"].exists()


def test_tailscale_watchdog_uninspected_component_qualifies_installed_message(tmp_path):
    env = {**_stage(tmp_path), "TAILSCALED_CAT_RC": "0"}
    p = _ts_paths(env)
    _fail_tailscale_inspect(env, p["service"])
    result = _run_apply(env)
    assert result.returncode == 0, result.stderr
    assert "Tailscale watchdog installed" not in result.stdout
    assert "Tailscale watchdog NOT fully installed" in result.stdout
    assert "NOT fully applied" in result.stdout
    assert p["script"].exists() and p["timer"].exists()
    assert not p["service"].exists()


def test_tailscale_watchdog_success_is_not_hidden_by_earlier_unrelated_failure(tmp_path):
    env = {**_stage(tmp_path), "TAILSCALED_CAT_RC": "0"}
    program = (
        f'set -euo pipefail; source "{LIB}"; '
        '_NETRES_FAILED=1; _NETRES_WROTE=2; _NETRES_STAMPED=0; '
        '_NETRES_KEPT=""; _NETRES_HEALED=""; '
        '_netres_install_tailscale_watchdog; '
        'printf "FAILED=%s WROTE=%s\\n" "$_NETRES_FAILED" "$_NETRES_WROTE"'
    )
    result = subprocess.run(
        ["/bin/bash", "-c", program],
        capture_output=True,
        text=True,
        timeout=30,
        env={"HOME": env["NETRES_ETC_ROOT"], **env},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Tailscale watchdog installed" in result.stdout
    assert "Tailscale watchdog NOT fully installed" not in result.stdout
    assert "FAILED=1 WROTE=5" in result.stdout
    assert all(path.exists() for path in _ts_paths(env).values())


# ── round 2: never write through a symlink (a masked unit) ───────────────


def _stand_in_for_dev_null(tmp_path: Path) -> Path:
    """A file standing in for /dev/null, so a write or chmod through the mask
    symlink is observable (and the real /dev/null is never at risk)."""
    target = tmp_path / "dev-null"
    target.write_text("")
    target.chmod(0o666)
    return target


def test_a_masked_tailscale_service_is_an_off_switch_and_its_target_is_untouched(tmp_path):
    env = {**_stage(tmp_path), "TAILSCALED_CAT_RC": "0"}
    p = _ts_paths(env)
    target = _stand_in_for_dev_null(tmp_path)
    p["service"].parent.mkdir(parents=True)
    p["service"].symlink_to(target)
    result = _run_apply(env)
    assert result.returncode == 0
    assert "genesis-tailscale-watchdog.service is masked (operator off switch)" in result.stdout
    assert p["service"].is_symlink()
    assert (target.read_text(), oct(target.stat().st_mode & 0o777)) == ("", "0o666")
    assert not p["script"].exists()


def test_the_writer_never_writes_or_chmods_through_a_symlink(tmp_path):
    """A masked networkd watchdog SERVICE (only its timer is unmasked first):
    tee would discard the unit and chmod 0644 would change the link's target,
    which for a real mask is /dev/null."""
    env = _stage(tmp_path)
    target = _stand_in_for_dev_null(tmp_path)
    service = _paths(env)["service"]
    service.parent.mkdir(parents=True)
    service.symlink_to(target)
    result = _run_apply(env)
    assert result.returncode == 0
    assert "is a symlink (a masked unit?)" in result.stdout
    assert "NOT fully applied" in result.stdout
    assert service.is_symlink()
    assert (target.read_text(), oct(target.stat().st_mode & 0o777)) == ("", "0o666")


# ── round 2: uninstall reports a root watchdog it could not remove ───────

UNINSTALL = REPO_ROOT / "scripts" / "uninstall.sh"

_UN_SUDO_STUB = """#!/bin/bash
[ -n "${SUDO_OK:-}" ] || exit 1
[ "$1" = "-n" ] && shift
exec "$@"
"""

_UN_SYSTEMCTL_STUB = """#!/bin/bash
if [ "$1" = "show" ]; then
    unit="$2"
    for failed in ${SYSTEMCTL_FAIL_UNITS:-}; do
        [ "$failed" = "$unit" ] && exit 1
    done
    for pair in ${UNIT_STATES:-}; do
        [ "${pair%%=*}" = "$unit" ] && { printf '%s\\n' "${pair#*=}"; exit 0; }
    done
    printf 'inactive\\n'
    exit 0
fi
exit 0
"""


def _run_removal(tmp_path: Path, **env) -> subprocess.CompletedProcess:
    root = tmp_path / "root"
    for rel in (
        "etc/systemd/system/genesis-tailscale-watchdog.service",
        "etc/systemd/system/genesis-tailscale-watchdog.timer",
        "usr/local/lib/genesis/tailscale-watchdog.py",
        "run/genesis-tailscale-watchdog.json",
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("sudo", _UN_SUDO_STUB), ("systemctl", _UN_SYSTEMCTL_STUB)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    block = (
        f'eval "$(sed -n "/^# BEGIN root-watchdog-remove/,/^# END root-watchdog-remove/p" '
        f'"{UNINSTALL}")"; bash -c "$GENESIS_ROOT_WATCHDOG_REMOVE"'
    )
    return subprocess.run(
        ["/bin/bash", "-c", block],
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "GENESIS_ROOT_WATCHDOG_PREFIX": str(root), **env},
    )


def test_uninstall_removes_the_root_watchdog_and_reports_nothing_left(tmp_path):
    result = _run_removal(tmp_path, SUDO_OK="1")
    marker = next(
        line.split('"', 2)[1]
        for line in UNINSTALL.read_text().splitlines()
        if line.startswith('GENESIS_ROOT_WATCHDOG_DONE="')
    )
    assert (result.returncode, result.stdout) == (0, marker + "\n")
    assert not any((tmp_path / "root").rglob("genesis-*watchdog*"))
    assert not (tmp_path / "root/usr/local/lib/genesis/tailscale-watchdog.py").exists()


def test_uninstall_without_sudo_names_what_survived(tmp_path):
    result = _run_removal(tmp_path, UNIT_STATES="genesis-tailscale-watchdog.timer=active")
    assert result.returncode == 1
    assert result.stdout.startswith("root watchdog still present:")
    assert "genesis-tailscale-watchdog.service" in result.stdout
    assert "tailscale-watchdog.py" in result.stdout
    assert result.stdout.rstrip().endswith("genesis-tailscale-watchdog.timer")


def test_uninstall_reports_a_timer_still_running_after_its_files_are_gone(tmp_path):
    result = _run_removal(
        tmp_path, SUDO_OK="1", UNIT_STATES="genesis-network-watchdog.timer=active"
    )
    assert result.returncode == 1
    assert result.stdout.strip() == "root watchdog still present: genesis-network-watchdog.timer"


@pytest.mark.parametrize(
    ("unit", "state"),
    [
        (unit, state)
        for unit in (
            "genesis-tailscale-watchdog.timer",
            "genesis-tailscale-watchdog.service",
            "genesis-network-watchdog.timer",
            "genesis-network-watchdog.service",
        )
        for state in ("activating", "active", "deactivating", "reloading")
    ],
)
def test_uninstall_reports_noninactive_watchdog_units(tmp_path, unit, state):
    result = _run_removal(tmp_path, SUDO_OK="1", UNIT_STATES=f"{unit}={state}")
    assert result.returncode == 1
    assert result.stdout.strip() == f"root watchdog still present: {unit}"


@pytest.mark.parametrize(
    ("unit", "state"),
    [
        (unit, state)
        for unit in (
            "genesis-tailscale-watchdog.timer",
            "genesis-tailscale-watchdog.service",
            "genesis-network-watchdog.timer",
            "genesis-network-watchdog.service",
        )
        for state in ("failed", "inactive")
    ],
)
def test_uninstall_accepts_inactive_or_failed_watchdog_units(tmp_path, unit, state):
    result = _run_removal(tmp_path, SUDO_OK="1", UNIT_STATES=f"{unit}={state}")
    marker = next(
        line.split('"', 2)[1]
        for line in UNINSTALL.read_text().splitlines()
        if line.startswith('GENESIS_ROOT_WATCHDOG_DONE="')
    )
    assert (result.returncode, result.stdout) == (0, marker + "\n")


@pytest.mark.parametrize(
    "unit",
    (
        "genesis-tailscale-watchdog.timer",
        "genesis-tailscale-watchdog.service",
        "genesis-network-watchdog.timer",
        "genesis-network-watchdog.service",
    ),
)
def test_uninstall_failed_state_query_reports_unit_still_present(tmp_path, unit):
    result = _run_removal(tmp_path, SUDO_OK="1", SYSTEMCTL_FAIL_UNITS=unit)
    assert (result.returncode, result.stdout.strip()) == (
        1,
        f"root watchdog still present: {unit}",
    )


def _run_root_watchdog_report(output):
    block = subprocess.run(
        [
            "sed",
            "-n",
            "/^# BEGIN root-watchdog-remove/,/^# END root-watchdog-remove/p",
            str(UNINSTALL),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    function = subprocess.run(
        ["sed", "-n", "/^report_root_watchdog_removal() {/,/^}/p", str(UNINSTALL)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    script = (
        "warn() { printf 'WARN %s\\n' \"$*\"; }\n"
        "ok() { printf '+ %s\\n' \"$*\"; }\n"
        "REMOVED=()\n"
        f"{block}\n"
        f"{function}\n"
        'report_root_watchdog_removal "$OUTPUT"\n'
        'printf "REMOVED_COUNT=%s\\n" "${#REMOVED[@]}"\n'
    )
    return subprocess.run(
        ["/bin/bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=10,
        env={"PATH": "/usr/bin:/bin", "OUTPUT": output},
    )


def test_root_watchdog_reporter_requires_completion_marker():
    result = _run_root_watchdog_report("")
    assert "Could not confirm" in result.stdout
    assert "+ Removed" not in result.stdout
    assert result.stdout.rstrip().endswith("REMOVED_COUNT=0")


def test_root_watchdog_reporter_strips_completion_marker_and_reports_success():
    marker = next(
        line.split('"', 2)[1]
        for line in UNINSTALL.read_text().splitlines()
        if line.startswith('GENESIS_ROOT_WATCHDOG_DONE="')
    )
    result = _run_root_watchdog_report(f"some text\n{marker}")
    assert result.stdout.startswith("some text\n+ Removed")
    assert marker not in result.stdout
    assert result.stdout.rstrip().endswith("REMOVED_COUNT=1")


def test_root_watchdog_reporter_keeps_left_warning():
    result = _run_root_watchdog_report(
        "root watchdog still present: genesis-tailscale-watchdog.timer"
    )
    assert "NOT fully removed" in result.stdout
    assert "+ Removed" not in result.stdout
    assert result.stdout.rstrip().endswith("REMOVED_COUNT=0")


def test_both_uninstall_paths_report_instead_of_claiming_success():
    text = UNINSTALL.read_text()
    assert text.count('report_root_watchdog_removal "$(') == 1
    assert '"$HOME/genesis/scripts/codebase_managed.py" uninstall' in text
    for match in re.finditer(r'report_root_watchdog_removal "\$\(', text):
        before = text[max(0, match.start() - 300) : match.start()]
        start = before.rfind('if [ "$DRY_RUN" = true ]; then')
        assert start >= 0
        assert before.find("else", start) > start
    assert (
        'ok "Removed root network and Tailscale watchdog timers"'
        in text.split("report_root_watchdog_removal() {")[1].split("\n}\n")[0]
    )


# ── round 3: the oneshot's timeout covers the worst supported run ────────


def test_the_oneshot_timeout_clears_the_worst_run_the_settings_allow():
    """A model of the helper's call sequence at every setting's maximum, each
    phase overrunning its own deadline by the one call in flight. Update it
    when the helper gains a call; it fails when the unit's TimeoutStartSec
    stops clearing the sum by 5 minutes, so the limit cannot drift below the
    settings again (it was 45 min against a 55 min run)."""
    import importlib.util
    import re

    spec = importlib.util.spec_from_file_location("tsw", TS_WATCHDOG)
    tsw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tsw)
    mx = {name: hi for name, (_default, _lo, hi) in tsw.SETTINGS.items()}
    call = mx["NETWD_TS_CALL_TIMEOUT_SEC"]
    worst = (
        call  # tailscaled ActiveState / UnitFileState
        + call  # status --json
        + 3 * call  # identity: scan start, after the scan, before try-restart
        + mx["NETWD_TS_SCAN_BUDGET_SEC"]
        + 3 * call  # the probe in flight when the budget ends: up to 3 pings
        + mx["NETWD_TS_RESTART_TIMEOUT_SEC"]
        + mx["NETWD_TS_POLL_SEC"]
        + call
        + 1  # the poll, one read past it, a 1s sleep
        + mx["NETWD_TS_VERIFY_SEC"]
        + call
        + 2  # the check, one ping past it, a 2s sleep
        # The home-DERP pin, on its own short timeout: derp-map, the pin before
        # the heal, the pin after it, and identity reads on both sides of it.
        + 5 * tsw.DERP_CALL_TIMEOUT_SEC
    )
    text = LIB.read_text()
    (minutes,) = re.findall(r"TimeoutStartSec=(\d+)min", text)
    assert int(minutes) * 60 >= worst + 300, (int(minutes) * 60, worst)


# ── Hand edits are kept, not overwritten (scripts/lib/managed_etc.sh) ────────


def test_a_watchdog_unit_edited_by_hand_is_kept_and_named(tmp_path):
    env = _stage(tmp_path)
    _run_apply(env)
    service = _paths(env)["service"]
    edited = service.read_text().replace("Type=oneshot", "Type=oneshot\nNice=10")
    service.write_text(edited)
    result = _run_apply(env)
    assert result.returncode == 0, result.stderr
    assert service.read_text() == edited
    assert "was edited by hand" in result.stdout
    assert f"{service}.d/override.conf" in result.stdout  # the unit-class remedy
    assert "a file edited by hand was kept" in result.stdout


def test_stamping_pre_stamp_files_never_reloads_networkd(tmp_path):
    """An install from before stamps holds the bare content. Adding the stamp is
    a comment change: daemon-reload for the units, but no networkd reload."""
    env = _stage(tmp_path)
    _run_apply(env)
    p = _paths(env)
    for key in ("keepconf", "service", "timer"):
        text = p[key].read_text()
        p[key].write_text(text[: text.index("# genesis-managed")])
    Path(env["SYSTEMCTL_LOG"]).write_text("")
    result = _run_apply(env)
    assert result.returncode == 0, result.stderr
    for key in ("keepconf", "service", "timer"):
        assert "# genesis-managed v1 sha256=" in p[key].read_text()
    calls = Path(env["SYSTEMCTL_LOG"]).read_text().splitlines()
    assert "daemon-reload" in calls
    assert "reload" not in calls  # the networkctl stub logs a bare "reload"


def test_the_watchdog_script_stays_unstamped(tmp_path):
    """The /usr/local/lib copy is an executable, not config: no stamp line."""
    env = _stage(tmp_path)
    _run_apply(env)
    assert _paths(env)["script"].read_text() == WATCHDOG.read_text()
