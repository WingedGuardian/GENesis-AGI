"""The runner unit's environment is one install-stable source for every caller (#5497)."""

import importlib.util
import os
import runpy
import subprocess
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[2] / "scripts/lib"


@pytest.fixture
def unit(monkeypatch):
    monkeypatch.syspath_prepend(str(LIB))
    spec = importlib.util.spec_from_file_location(
        "_runner_env_unit", LIB / "codebase_managed_unit.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bus(monkeypatch, unit, *, manager, service, load_state="loaded", unset=None, files=None, passed=None,
        slice_name=None):
    unset = {"type": "as", "data": []} if unset is None else unset
    files = {"type": "a(sb)", "data": []} if files is None else files
    passed = {"type": "as", "data": []} if passed is None else passed
    properties = dict(
        Unit={"LoadState": {"type": "s", "data": load_state}},
        Service={"Environment": service, "UnsetEnvironment": unset,
                 "EnvironmentFiles": files, "PassEnvironment": passed},
    )
    if slice_name is not None:
        properties["Service"]["Slice"] = {"type": "s", "data": slice_name}
    monkeypatch.setattr(
        unit,
        "loaded_properties",
        lambda name, interface: (
            (name == unit.RUNNER_UNIT or pytest.fail(name)) and properties[interface]
        ),
    )
    monkeypatch.setattr(unit, "bus_call", lambda *args: {"type": "v", "data": [manager]})


def test_unit_environment_overlays_the_manager_and_later_entries_win(monkeypatch, unit):
    bus(
        monkeypatch,
        unit,
        manager={"type": "as", "data": ["PATH=/manager/bin", "HOME=/home/owner", "LANG=C.UTF-8"]},
        service={
            "type": "as",
            "data": ["PATH=/first", "PATH=/unit/bin", "CODE_INTEL_WATCHDOG_LOAD_MAX=14", "EMPTY="],
        },
    )
    monkeypatch.setenv("TERM", "caller-only")
    assert unit.runner_environment() == {
        "PATH": "/unit/bin",
        "HOME": "/home/owner",
        "LANG": "C.UTF-8",
        "CODE_INTEL_WATCHDOG_LOAD_MAX": "14",
        "EMPTY": "",
    }


def test_unset_environment_applies_last_like_systemd(monkeypatch, unit):
    """Codex on #5538: a drop-in's UnsetEnvironment= must not be undone."""
    bus(
        monkeypatch,
        unit,
        manager={"type": "as", "data": ["PATH=/manager/bin", "CODE_INTEL_INDEX_DISABLE=1",
                                        "LANG=C.UTF-8", "HOME=/home/owner"]},
        service={"type": "as", "data": ["CODE_INTEL_WATCHDOG_LOAD_MAX=14"]},
        unset={"type": "as", "data": ["CODE_INTEL_INDEX_DISABLE", "LANG=en_US.UTF-8",
                                      "HOME=/home/owner", "CODE_INTEL_WATCHDOG_LOAD_MAX", "ABSENT"]},
    )
    assert unit.runner_environment() == {"PATH": "/manager/bin", "LANG": "C.UTF-8"}


@pytest.mark.parametrize(
    "files,passed",
    [([["/etc/genesis/runner.env", False]], []), ([], ["CODE_INTEL_INDEX_DISABLE"])],
)
def test_sources_invisible_on_the_bus_refuse_instead_of_drifting(monkeypatch, unit, files, passed):
    """Premise check on #5538: EnvironmentFile=/PassEnvironment= values are not on the bus."""
    bus(monkeypatch, unit, manager={"type": "as", "data": ["PATH=/manager/bin"]},
        service={"type": "as", "data": []}, files={"type": "a(sb)", "data": files},
        passed={"type": "as", "data": passed})
    with pytest.raises(unit.RunnerEnvironmentUnsupported, match="not supported"):
        unit.runner_environment()


@pytest.mark.parametrize(
    "case", ["not-found", "manager-type", "manager-item", "service-type", "no-path",
             "unset-missing", "unset-item", "files-type", "passed-missing"]
)
def test_unreadable_or_malformed_runner_environment_refuses(monkeypatch, unit, case):
    manager = {"type": "as", "data": ["PATH=/manager/bin"]}
    service = {"type": "as", "data": []}
    unset = files = passed = None
    load_state = "loaded"
    if case == "not-found":
        load_state = "not-found"
    elif case == "manager-type":
        manager = {"type": "s", "data": "PATH=/manager/bin"}
    elif case == "manager-item":
        manager = {"type": "as", "data": ["PATH"]}
    elif case == "service-type":
        service = {"type": "as", "data": [7]}
    elif case == "unset-missing":
        unset = {"type": "s", "data": ""}
    elif case == "unset-item":
        unset = {"type": "as", "data": [""]}
    elif case == "files-type":
        files = {"type": "as", "data": []}
    elif case == "passed-missing":
        passed = {"type": "s", "data": ""}
    else:
        manager = {"type": "as", "data": ["HOME=/home/owner"]}
    bus(monkeypatch, unit, manager=manager, service=service, load_state=load_state, unset=unset,
        files=files, passed=passed)
    with pytest.raises(ValueError):
        unit.runner_environment()


@pytest.mark.parametrize("slice_name", ["app.slice", "../app.slice", "-.slice", None])
def test_runner_configuration_reads_the_slice_beside_the_environment(monkeypatch, unit, slice_name):
    reads = []
    bus(monkeypatch, unit, manager={"type": "as", "data": ["PATH=/manager/bin"]},
        service={"type": "as", "data": ["CODE_INTEL_INDEX_DISABLE=0"]}, slice_name=slice_name)
    loaded = unit.loaded_properties
    monkeypatch.setattr(unit, "loaded_properties", lambda name, interface: reads.append(interface)
                        or loaded(name, interface))
    expected = {"PATH": "/manager/bin", "CODE_INTEL_INDEX_DISABLE": "0"}
    if slice_name == "app.slice":
        assert unit.runner_configuration() == (expected, "app.slice")
    else:
        with pytest.raises(ValueError):
            unit.runner_configuration()
    assert reads.count("Service") == 1
    assert unit.runner_environment() == expected  # environment-only readers never need Slice


def test_bus_failure_is_a_typed_refusal(monkeypatch, unit):
    def failed(*args):
        raise subprocess.CalledProcessError(1, ["busctl"])

    monkeypatch.setattr(unit, "loaded_properties", failed)
    with pytest.raises(ValueError, match="unreadable"):
        unit.runner_environment()


RESERVED = {
    "CODE_INTEL_CHILD_REQUIRE_WORKLOAD_SLICE": "1",
    "CODE_INTEL_CHILD_CAP_BYTES": "8",
    "CODE_INTEL_CHILD_SCOPE_UNIT": "unit",
    "CODE_INTEL_CHILD_RESERVE_BYTES": "2",
    "CODE_INTEL_FILE_CACHE_RESERVE_BYTES": "2",
}


@pytest.mark.parametrize("provider", ["cbm", "gitnexus"])
def test_native_base_is_the_fixed_list_and_nothing_from_the_caller(provider):
    namespace = runpy.run_path(str(LIB / "code_intel_owner.py"))
    runner = {
        "PATH": "/unit/bin",
        "HOME": "/home/owner",
        "LANG": "C.UTF-8",
        "SSH_AUTH_SOCK": "/agent",
        "GITNEXUS_BIN": "/opt/gitnexus",
        "CODE_INTEL_WATCHDOG_LOAD_MAX": "14",
    }
    control = dict(
        RESERVED,
        TERM="caller",
        PATH="/caller/bin",
        TMPDIR="/caller/tmp",
        DBUS_SESSION_BUS_ADDRESS="bus",
        CODE_INTEL_CHILD_ADMIT_CAP_BYTES="caller-exported",  # ambient, not reservation-derived
    )
    base = namespace["native_base_environment"](control, dict(runner), provider)
    expected = dict(
        RESERVED,
        PATH="/unit/bin",
        HOME="/home/owner",
        XDG_RUNTIME_DIR=f"/run/user/{os.getuid()}",
        GENESIS_HOME="/home/owner/.genesis",
    )
    if provider == "gitnexus":
        expected["GITNEXUS_BIN"] = "/opt/gitnexus"
    assert base == expected
    runner.update(XDG_RUNTIME_DIR="/run/user/synthetic", GENESIS_HOME="/state")
    base = namespace["native_base_environment"](control, runner, provider)
    assert base["XDG_RUNTIME_DIR"] == "/run/user/synthetic" and base["GENESIS_HOME"] == "/state"


def test_native_base_without_path_is_a_typed_refusal():
    namespace = runpy.run_path(str(LIB / "code_intel_owner.py"))
    with pytest.raises(ValueError, match="no PATH"):
        namespace["native_base_environment"](dict(RESERVED), {"HOME": "/home/owner"}, "cbm")
