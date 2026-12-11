"""Local pressure policy with synthetic kernel files and the real shell sampler."""

import os
import select
import shlex
import subprocess
from pathlib import Path

import pytest

from tests.test_scripts.code_intel_consumer_fixture import _commit_fixture
from tests.test_scripts.test_code_intel_owned_child import toy as toy
from tests.test_scripts.test_code_intel_runtime_capsule import runtime
from tests.test_scripts.test_code_intel_source import case
from tests.test_scripts.test_code_intel_source import isolated_modules as isolated_modules

ROOT = Path(__file__).resolve().parents[2]
SAMPLER = ROOT / "scripts/lib/proc_pressure.sh"


def pressure_file(value):
    return f"some avg10={value} avg60=0.00 avg300=0.00 total=0\nfull avg10={value} avg60=0.00 avg300=0.00 total=0\n"


@pytest.mark.parametrize(
    ("phase", "cpu", "io", "memory", "status"),
    [
        ("idle", "0.00", "0.00", "0.00", 0),
        ("idle", "10.00", "10.00", "10.00", 0),
        ("idle", "10.01", "0.00", "0.00", 1),
        ("idle", "0.00", "10.01", "0.00", 1),
        ("idle", "0.00", "0.00", "10.01", 1),
        ("starved", "20.00", "20.00", "10.00", 0),
        ("starved", "20.01", "0.00", "0.00", 1),
        ("starved", "0.00", "0.00", "10.01", 1),
        # Worker CPUQuota can contribute to root CPU PSI without harming siblings.
        ("scope", "90.00", "0.00", "0.00", 0),
        ("scope", "90.00", "25.01", "0.00", 1),
        ("scope", "90.00", "0.00", "10.01", 1),
        ("pgid", "25.01", "0.00", "0.00", 1),
        ("pgid", "25.00", "25.00", "10.00", 0),
        ("idle", None, "0.00", "0.00", 2),
        ("scope", "0.00", None, "0.00", 2),
        ("scope", "0.00", "garbled", "0.00", 2),
        ("scope", "0.00", "0.00", "101.00", 2),
    ],
)
def test_incus_sample(tmp_path, phase, cpu, io, memory, status):
    for name, value in (("cpu", cpu), ("io", io), ("memory", memory)):
        if value is not None:
            (tmp_path / f"{name}.pressure").write_text(pressure_file(value))
    result = subprocess.run(
        [
            "/bin/bash", "-u", "-c",
            'source "$1"; cgroot=$2; _pressure_cgroup_root() { printf "%s" "$cgroot"; }; '
            '_pressure_scope_cpu_capped() { return 0; }; '
            'pressure_loadavg1() { printf 99; }; pressure_iowait_pct() { printf 99; }; '
            'pressure_sample incus "$3" 2 10',
            "_", str(SAMPLER), str(tmp_path), phase,
        ],
        text=True, capture_output=True, timeout=5,
    )
    assert result.returncode == status, result.stdout + result.stderr
    assert "load=99" not in result.stdout
    if status == 2:
        assert "unavailable" in result.stdout
    else:
        assert f"io.full.avg10={io}%" in result.stdout


@pytest.mark.parametrize(("cpu", "io", "status"), [("2", "10", 0), ("2.01", "10", 1), ("2", "11", 1)])
def test_host_threshold_units(cpu, io, status):
    result = subprocess.run(
        ["/bin/bash", "-u", "-c", 'source "$1"; pressure_sample "$(pressure_source)" idle 2 10',
         "_", str(SAMPLER)],
        env={**os.environ, "CODE_INTEL_FAKE_LOADAVG": cpu, "CODE_INTEL_FAKE_IOWAIT": io},
        text=True, capture_output=True, timeout=5,
    )
    assert result.returncode == status, result.stdout + result.stderr
    assert result.stdout.strip() == f"load={cpu} iowait={io}%"


@pytest.mark.parametrize(("kind", "expected"), [("lxc", "incus"), ("lxc-libvirt", "incus"), ("none", "host"), ("docker", "host")])
def test_mode_selection(monkeypatch, kind, expected):
    for name in ("FAKE_LOADAVG", "FAKE_IOWAIT", "PROC_LOADAVG", "PROC_STAT"):
        monkeypatch.delenv(f"CODE_INTEL_{name}", raising=False)
    result = subprocess.run(
        ["/bin/bash", "-u", "-c",
         'source "$1"; kind="$2"; _pressure_container_kind() { printf "%s" "$kind"; }; pressure_source',
         "_", str(SAMPLER), kind],
        text=True, capture_output=True, timeout=5, check=True,
    )
    assert result.stdout == expected


def test_fallback_watchdog_obeys_local_cpu_pressure(tmp_path):
    (tmp_path / "cpu.pressure").write_text(pressure_file("29.25"))
    for name in ("io", "memory"):
        (tmp_path / f"{name}.pressure").write_text(pressure_file("0.00"))
    result = subprocess.run(
        [
            "/bin/bash", "-u", "-c",
            """
source "$1"
source "$2"
cgroot=$3
_pressure_cgroup_root() { printf '%s' "$cgroot"; }
_log() { printf '%s\n' "$*" >&2; }
_wd_pause() { printf 'pause\n'; }
_wd_resume() { printf 'resume\n'; }
_wd_kill() { printf 'unexpected-stop\n'; }
_wd_alive() { [ "$round" -lt 2 ]; }
_wd_wait() {
    round=$(( round + 1 ))
    printf 'some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n' > "$cgroot/cpu.pressure"
}
round=0
MODE=full
_WD_WALL_FULL=120 _WD_CONT_PAUSE_MAX=120 _WD_INTERVAL=.02 _WD_BAD_SAMPLES=2
_WD_WARMUP_S=30 _WD_WARMUP_INTERVAL=.02 _WD_LOAD_MAX=4 _WD_IOWAIT_MAX=25
_watchdog pgid harmless 0 incus
""",
            "_", str(SAMPLER), str(ROOT / "scripts/lib/code_intel_scope.sh"), str(tmp_path),
        ],
        text=True, capture_output=True, timeout=5, check=True,
    )
    assert result.stdout.splitlines() == ["pause", "resume"]


@pytest.mark.parametrize("scenario", ["finite", "unlimited", "manager-unavailable", "missing-telemetry"])
def test_sealed_incus_monitor_routes_pressure_safely(tmp_path, monkeypatch, toy, scenario):
    root, source, baseline = case(tmp_path, monkeypatch, "runner")
    pressure = tmp_path / "local cgroup"
    pressure.mkdir()
    cpu = pressure / "cpu.pressure"
    cpu.write_text(pressure_file("90.00"))
    (pressure / "memory.pressure").write_text(pressure_file("0.00"))
    io = pressure / "io.pressure"
    if scenario != "missing-telemetry":
        io.write_text(pressure_file("0.00"))
    helper = root / "scripts/lib/proc_pressure.sh"
    manager = ("return 1" if scenario == "manager-unavailable"
               else "printf '/%s.scope' \"$1\"")
    with helper.open("a") as handle:
        handle.write(
            "\npressure_source() { printf incus; }\n"
            f"_pressure_cgroup_root() {{ printf %s {shlex.quote(str(pressure))}; }}\n"
            f"_pressure_scope_group() {{ {manager}; }}\n"
            f"_pressure_scope_mount() {{ printf %s {shlex.quote(str(pressure))}; }}\n"
        )
    _commit_fixture(root)
    snapshot = source.capture(root, "runner", baseline.buffers[source.SELF])
    modules = snapshot.assemble()
    value = runtime(snapshot, modules)
    value["policy"]["watchdog"].update(interval=".02", warmup_interval=".02")
    scope = pressure / (value["reservation"]["unit"] + ".scope")
    scope.mkdir()
    (scope / "cpu.max").write_text("max 100000\n" if scenario == "unlimited" else "200000 100000\n")
    (pressure / "cpuset.cpus.effective").write_text("0-3\n")
    (pressure / "cgroup.subtree_control").write_text("cpu memory pids\n")
    (pressure / "cpu.max").write_text("max 100000\n")
    helper.unlink()
    (root / "scripts/lib/code_intel_scope.sh").unlink()
    command = modules["owner"].monitor_command(snapshot.with_runtime(value), modules, toy.pid)
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True, bufsize=0) as monitor:
        try:
            if scenario == "missing-telemetry":
                assert monitor.wait(timeout=5) == 125
                assert monitor.stdout.read() == b""
                assert b"container pressure unavailable before startup" in monitor.stderr.read()
            else:
                def record():
                    assert select.select([monitor.stdout], [], [], 5)[0]
                    return monitor.stdout.readline()

                assert record() == b"ready\n"
                if scenario == "finite":
                    assert not select.select([monitor.stdout], [], [], .2)[0], "worker quota must not freeze itself"
                else:
                    assert record() == b"freeze\n"
                    next_cpu = pressure / "cpu.fixture"
                    next_cpu.write_text(pressure_file("0.00"))
                    next_cpu.replace(cpu)
                    assert record() == b"thaw\n"
                # Atomic fixture replacement gives the monitor complete kernel samples.
                for pressure_value, expected in (("30.00", b"freeze\n"), ("0.00", b"thaw\n")):
                    replacement = pressure / "io.fixture"
                    replacement.write_text(pressure_file(pressure_value))
                    replacement.replace(io)
                    assert record() == expected
        finally:
            monitor.stdin.close()
            expected_status = 125 if scenario == "missing-telemetry" else 0
            try:
                assert monitor.wait(timeout=5) == expected_status
            finally:
                if monitor.poll() is None:
                    monitor.kill()  # This fixture's owned monitor only.
                    monitor.wait(timeout=5)
    assert toy.poll() is None


@pytest.mark.parametrize(
    ("cpu_max", "location", "requested", "expected"),
    [
        ("200000 100000\n", "scope", "200%", 0),
        ("100000 100000\n", "scope", "100%", 0),
        ("200000 100000\n", "scope", "100%", 1),
        ("300000 100000\n", "scope", "300%", 1),
        ("max 100000\n", "scope", "200%", 1),
        ("0 100000\n", "scope", "200%", 1),
        ("200000 100000 extra\n", "scope", "200%", 1),
        (None, "scope", "200%", 1),
        ("200000 100000\n", "wrong-unit", "200%", 1),
        ("200000 100000\n", "different-mount", "200%", 1),
        ("200000 100000\n", "symlink", "200%", 1),
        ("200000 100000\n", "small-cpuset", "200%", 1),
        ("200000 100000\n", "exact-headroom", "200%", 0),
        ("200000 100000\n", "overlap-cpuset", "200%", 1),
        ("200000 100000\n", "no-cpuset", "200%", 1),
        ("200000 100000\n", "inherited-cpuset", "200%", 0),
        ("200000 100000\n", "inherited-small", "200%", 1),
        ("200000 100000\n", "delegated-cpuset", "200%", 1),
        ("200000 100000\n", "missing-control", "200%", 1),
        ("200000 100000\n", "malformed-control", "200%", 1),
        ("200000 100000\n", "unreadable-control", "200%", 1),
        ("200000 100000\n", "tight-parent", "200%", 1),
        ("200000 100000\n", "tight-root", "200%", 1),
        ("200000 100000\n", "exact-parent", "200%", 0),
        ("200000 100000\n", "near-parent", "200%", 1),
        ("200000 100000\n", "unknown-parent", "200%", 1),
    ],
)
def test_runtime_cpu_exception_requires_proof(tmp_path, cpu_max, location, requested, expected):
    unit = "code-intel-000000000000-cbm-123"
    leaf = "another.scope" if location == "wrong-unit" else unit + ".scope"
    parent = tmp_path / "parent.slice"
    group = f"parent.slice/{leaf}"
    actual = parent / ("other.scope" if location == "symlink" else leaf)
    actual.mkdir(parents=True)
    if cpu_max is not None:
        (actual / "cpu.max").write_text(cpu_max)
    inherited = {"inherited-cpuset", "inherited-small", "delegated-cpuset", "missing-control",
                 "malformed-control", "unreadable-control"}
    if location in inherited:
        (tmp_path / "cpuset.cpus.effective").write_text("0-1\n" if location == "inherited-small" else "0-3\n")
        root_control = {"delegated-cpuset": "cpu cpuset memory", "malformed-control": "cpu +memory"}
        (tmp_path / "cgroup.subtree_control").write_text(root_control.get(location, "cpu memory pids") + "\n")
        if location != "missing-control":
            control = parent / "cgroup.subtree_control"
            control.write_text("cpu memory pids\n")
            if location == "unreadable-control":
                control.chmod(0)
                if os.access(control, os.R_OK):
                    control.unlink()  # Root can still read it, so make it a non-file.
                    control.mkdir()
    elif location != "no-cpuset":
        cpus = {"small-cpuset": "0-1", "exact-headroom": "1,3-4",
                "overlap-cpuset": "0-2,2-3"}.get(location, "0-3")
        (actual / "cpuset.cpus.effective").write_text(cpus + "\n")
    if location != "unknown-parent":
        quota = {"tight-parent": "250000 100000", "exact-parent": "150000 50000",
                 "near-parent": "149999 50000"}.get(location, "max 100000")
        (parent / "cpu.max").write_text(quota + "\n")
    (tmp_path / "cpu.max").write_text("250000 100000\n" if location == "tight-root" else "max 100000\n")
    if location == "symlink":
        (tmp_path / group).symlink_to(actual, target_is_directory=True)
    mount = tmp_path / group if location == "different-mount" else tmp_path
    result = subprocess.run(
        ["/bin/bash", "-u", "-c",
         'source "$1"; fixture_group=$2; fixture_mount=$3; '
         '_pressure_scope_group() { printf "/%s" "$fixture_group"; }; '
         '_pressure_scope_mount() { printf "%s" "$fixture_mount"; }; '
         '_pressure_scope_cpu_capped "$4" "$5" "$6"',
         "_", str(SAMPLER), group, str(mount), str(tmp_path), unit, requested],
        text=True, capture_output=True, timeout=5,
    )
    assert result.returncode == expected, result.stdout + result.stderr


def test_the_scope_lookup_kill_after_selects_gnu_timeout_inline():
    """The sampler runs sealed, with no checkout to source gnu_timeout.sh from, so its
    one kill-after picks GNU's `timeout` itself. The repo-wide sweep cannot see a call
    on a variable (test_gnu_timeout.py), so this holds it."""
    text = SAMPLER.read_text()
    body = text[text.index("_pressure_scope_group() {"):]
    body = body[:body.index("\n}\n")]
    assert "[ -x /usr/bin/gnutimeout ] && t=/usr/bin/gnutimeout" in body
    assert '"$t" --foreground --kill-after=' in body
    assert "/usr/bin/timeout --" not in body
