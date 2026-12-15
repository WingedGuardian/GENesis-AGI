"""Issue #4109: the Qdrant exact-default migration must run on the update path.

scripts/install.sh carried the only copy of the migration (MemoryMax 4G ->
25%, OOMScoreAdjust -500 -> 100), but qdrant.service is written inline by the
installer and has no template, so bootstrap.sh's template-sync loop -- the
path update.sh runs on every normal update -- could never reach it. The
migration now lives once in scripts/lib/qdrant_unit.sh and is called from
both install.sh and bootstrap.sh.

These tests execute the shipped bootstrap block verbatim (extracted between
its anchor comments, the same way test_managed_units_sh.py drives bootstrap
blocks) against owned unit files, with systemctl stubbed to record its calls
and do nothing. The matrix is the one issue #4109 measured for the installer:
three MemoryMax values (legacy 4G, current 25%, custom 8G) by three
OOMScoreAdjust values (legacy -500, current 100, custom 200), plus a
repeat-run idempotence control.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"
BOOTSTRAP = SCRIPTS / "bootstrap.sh"
INSTALL = SCRIPTS / "install.sh"
UPDATE = SCRIPTS / "update.sh"
LIB = SCRIPTS / "lib" / "qdrant_unit.sh"

UNIT_TEMPLATE = """\
[Unit]
Description=Qdrant Vector Database

[Service]
Type=simple
ExecStart=/usr/local/bin/qdrant --config-path /opt/qdrant/config.yaml
MemoryMax={memory}
OOMScoreAdjust={oom}
Restart=on-failure
"""

MEMORY_CASES = {"4G": "25%", "25%": "25%", "8G": "8G"}
OOM_CASES = {"-500": "100", "100": "100", "200": "200"}


def _bootstrap_qdrant_block() -> str:
    """The shipped bootstrap migration block, verbatim, anchors included."""
    text = BOOTSTRAP.read_text()
    start = text.index("    # --- Qdrant legacy-default migration ---")
    end = text.index("    # Retire graph engine copies", start)
    block = text[start:end]
    assert "genesis_qdrant_unit_migrate" in block
    assert "try-restart qdrant.service" in block
    return block


def _run_bootstrap_block(
    tmp_path: Path,
    unit_text: str | None,
    *,
    runs: int = 1,
    lib_text: str | None = None,
    fail_try_restart: bool = False,
):
    """Run the bootstrap block `runs` times against an owned unit dir.

    systemctl is a recording stub: no service is touched. `lib_text` swaps in
    a stub shared lib (for the partial-migration case, which a real
    filesystem cannot produce deterministically), mirroring
    `_run_install_block`. Returns (CompletedProcess, recorded calls, unit
    path, summary path).
    """
    units = tmp_path / "units"
    units.mkdir()
    unit = units / "qdrant.service"
    if unit_text is not None:
        unit.write_text(unit_text)
    scripts_dir = SCRIPTS
    if lib_text is not None:
        scripts_dir = tmp_path / "scripts"
        (scripts_dir / "lib").mkdir(parents=True)
        (scripts_dir / "lib" / "qdrant_unit.sh").write_text(lib_text)
    calls = tmp_path / "systemctl.calls"
    summary = tmp_path / "summary"
    block = _bootstrap_qdrant_block()
    systemctl_stub = (
        f"systemctl() {{ printf '%s\\n' \"$*\" >> {str(calls)!r}; "
        + ('case "$*" in *try-restart*) return 1 ;; esac; ' if fail_try_restart else "")
        + "}\n"
    )
    script = (
        "set -euo pipefail\n"
        f"SYSTEMD_USER_DIR={str(units)!r}\n"
        f"SCRIPT_DIR={str(scripts_dir)!r}\n"
        "SERVICES_UPDATED=0\n"
        "GENESIS_MU_CHANGED=0\n"
        f"GENESIS_DEPLOY_SUMMARY={str(summary)!r}\n"
        + systemctl_stub
        + "genesis_mu_summary() { printf '%s\\n' \"$*\" >> \"$GENESIS_DEPLOY_SUMMARY\"; }\n"
        + (block * runs)
        + 'echo "MIGRATED=${GENESIS_QDRANT_MIGRATED:-unset}"\n'
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    recorded = calls.read_text().splitlines() if calls.exists() else []
    return result, recorded, unit, summary


def _install_qdrant_migration_block() -> str:
    """The shipped install.sh migration block, verbatim, anchors included."""
    text = INSTALL.read_text()
    start = text.index("    # shellcheck source=lib/qdrant_unit.sh\n")
    end = text.index('else\n    echo "    - Qdrant binary not found', start)
    block = text[start:end]
    assert "genesis_qdrant_unit_migrate" in block
    assert "setup_warn" in block
    return block


def _run_install_block(
    tmp_path: Path,
    unit_text: str | None,
    *,
    lib_text: str | None = None,
    dir_mode: int | None = None,
):
    """Run the shipped install.sh migration block against an owned unit dir.

    The shared lib is sourced through SCRIPT_DIR exactly as install.sh does;
    `lib_text` swaps in a stub (for the partial-migration case, which a real
    filesystem cannot produce deterministically), `dir_mode` makes the unit
    dir unwritable. setup_warn and systemctl are recording stubs. Returns
    (CompletedProcess, recorded systemctl calls, recorded setup warnings,
    unit path).
    """
    units = tmp_path / "units"
    units.mkdir()
    unit = units / "qdrant.service"
    if unit_text is not None:
        unit.write_text(unit_text)
    scripts = tmp_path / "scripts"
    (scripts / "lib").mkdir(parents=True)
    lib = scripts / "lib" / "qdrant_unit.sh"
    if lib_text is None:
        lib.symlink_to(LIB)
    else:
        lib.write_text(lib_text)
    calls = tmp_path / "systemctl.calls"
    warnings = tmp_path / "warnings"
    script = (
        "set -euo pipefail\n"
        f"SYSTEMD_USER_DIR={str(units)!r}\n"
        f"SCRIPT_DIR={str(scripts)!r}\n"
        f"systemctl() {{ printf '%s\\n' \"$*\" >> {str(calls)!r}; }}\n"
        f"setup_warn() {{ printf '%s\\n' \"$1\" >> {str(warnings)!r}; }}\n"
        + _install_qdrant_migration_block()
    )
    if dir_mode is not None:
        units.chmod(dir_mode)
    try:
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    finally:
        if dir_mode is not None:
            units.chmod(0o700)
    recorded = calls.read_text().splitlines() if calls.exists() else []
    warned = warnings.read_text().splitlines() if warnings.exists() else []
    return result, recorded, warned, unit


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory write permission")
def test_install_records_rc2_failure_as_a_setup_warning(tmp_path):
    """A readable unit in an unwritable dir fails the rewrite (rc=2, nothing
    migrated). Strict-mode validation must see that through setup_warn."""
    original = UNIT_TEMPLATE.format(memory="4G", oom="-500")
    result, calls, warned, unit = _run_install_block(tmp_path, original, dir_mode=0o500)
    assert result.returncode == 0, result.stdout + result.stderr
    assert warned == ["qdrant.service legacy-default migration failed (see above)"]
    assert calls == []
    assert "already exists" not in result.stdout
    assert unit.read_text() == original


def test_install_records_a_partial_migration_failure_even_when_migrated(tmp_path):
    """The regression: one directive written, the next failed -> rc=2 with
    GENESIS_QDRANT_MIGRATED=1. The restart still runs (something WAS
    rewritten), and the failure is still recorded as a setup warning."""
    fake_lib = (
        "GENESIS_QDRANT_MIGRATED=0\n"
        "genesis_qdrant_unit_migrate() {\n"
        "    GENESIS_QDRANT_MIGRATED=1\n"
        '    echo "    ~ qdrant.service MemoryMax 4G -> 25% (portable)"\n'
        '    echo "    WARNING: could not migrate qdrant.service '
        'OOMScoreAdjust -500 -> 100; left unchanged"\n'
        "    return 2\n"
        "}\n"
    )
    result, calls, warned, _unit = _run_install_block(
        tmp_path, UNIT_TEMPLATE.format(memory="4G", oom="-500"), lib_text=fake_lib
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert warned == ["qdrant.service legacy-default migration failed (see above)"]
    assert calls == ["--user daemon-reload", "--user try-restart qdrant.service"]


def test_install_records_no_setup_warning_when_the_unit_needs_no_migration(tmp_path):
    result, calls, warned, _unit = _run_install_block(
        tmp_path, UNIT_TEMPLATE.format(memory="25%", oom="100")
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert warned == []
    assert calls == []
    assert "already exists" in result.stdout


@pytest.mark.parametrize("memory", list(MEMORY_CASES))
@pytest.mark.parametrize("oom", list(OOM_CASES))
def test_bootstrap_migrates_only_the_exact_legacy_defaults(tmp_path, memory, oom):
    result, calls, unit, _summary = _run_bootstrap_block(
        tmp_path, UNIT_TEMPLATE.format(memory=memory, oom=oom)
    )
    migrated = memory == "4G" or oom == "-500"
    expected = UNIT_TEMPLATE.format(memory=MEMORY_CASES[memory], oom=OOM_CASES[oom])

    assert result.returncode == 0, result.stdout + result.stderr
    assert unit.read_text() == expected, "only the exact legacy defaults may change"
    assert f"MIGRATED={'1' if migrated else '0'}" in result.stdout
    # daemon-reload always runs (bootstrap reloads unconditionally); the
    # try-restart -- inert here, a recording stub -- is requested only when
    # the migration rewrote the unit, and only after the reload.
    assert calls == ["--user daemon-reload"] + (
        ["--user try-restart qdrant.service"] if migrated else []
    )
    if memory == "4G":
        assert "~ qdrant.service MemoryMax 4G -> 25%" in result.stdout
    if oom == "-500":
        assert "~ qdrant.service OOMScoreAdjust -500 -> 100" in result.stdout


def test_bootstrap_qdrant_migration_is_idempotent_on_repeat_run(tmp_path):
    result, calls, unit, _summary = _run_bootstrap_block(
        tmp_path, UNIT_TEMPLATE.format(memory="4G", oom="-500"), runs=2
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert unit.read_text() == UNIT_TEMPLATE.format(memory="25%", oom="100")
    # One restart total: the second run finds the current defaults and does
    # not ask for another.
    assert calls.count("--user try-restart qdrant.service") == 1
    assert calls.count("--user daemon-reload") == 2


def _fake_lib(*, migrated: int, rc: int) -> str:
    return (
        "GENESIS_QDRANT_MIGRATED=0\n"
        "genesis_qdrant_unit_migrate() {\n"
        f"    GENESIS_QDRANT_MIGRATED={migrated}\n"
        '    echo "  WARNING: could not migrate qdrant.service; left unchanged"\n'
        f"    return {rc}\n"
        "}\n"
    )


def test_bootstrap_records_a_partial_migration_failure_even_when_migrated(tmp_path):
    """The bootstrap twin of the install.sh regression: one directive written,
    the next failed -> rc=2 with GENESIS_QDRANT_MIGRATED=1. The deploy summary
    must carry BOTH the update and the WARNING (an elif on migrated used to
    swallow the warning), and the restart still runs."""
    result, calls, _unit, summary = _run_bootstrap_block(
        tmp_path,
        UNIT_TEMPLATE.format(memory="4G", oom="-500"),
        lib_text=_fake_lib(migrated=1, rc=2),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    text = summary.read_text() if summary.exists() else ""
    assert "updated qdrant.service:" in text
    assert "WARNING qdrant.service:" in text
    assert calls == ["--user daemon-reload", "--user try-restart qdrant.service"]


def test_bootstrap_records_rc2_failure_with_nothing_migrated(tmp_path):
    """rc=2 with nothing migrated: the WARNING reaches the deploy summary and
    no restart is requested."""
    result, calls, _unit, summary = _run_bootstrap_block(
        tmp_path,
        UNIT_TEMPLATE.format(memory="4G", oom="-500"),
        lib_text=_fake_lib(migrated=0, rc=2),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    text = summary.read_text() if summary.exists() else ""
    assert "WARNING qdrant.service:" in text
    assert "updated qdrant.service:" not in text
    assert calls == ["--user daemon-reload"]


def test_bootstrap_warns_when_qdrant_try_restart_fails_after_migration(tmp_path):
    """If try-restart fails after migrating the unit, the next run will see the
    migrated unit and skip restarting, so the deploy summary must carry a
    WARNING qdrant.service: line noting the new limits are not live yet."""
    result, calls, unit, summary = _run_bootstrap_block(
        tmp_path,
        UNIT_TEMPLATE.format(memory="4G", oom="-500"),
        fail_try_restart=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert unit.read_text() == UNIT_TEMPLATE.format(memory="25%", oom="100")
    assert calls == ["--user daemon-reload", "--user try-restart qdrant.service"]
    lines = summary.read_text().splitlines() if summary.exists() else []
    assert any(
        line.startswith("WARNING qdrant.service:") and "not live" in line
        for line in lines
    ), lines


def test_bootstrap_leaves_a_unit_without_the_directives_alone(tmp_path):
    text = "[Service]\nExecStart=/usr/local/bin/qdrant\n"
    result, calls, unit, _summary = _run_bootstrap_block(tmp_path, text)
    assert result.returncode == 0, result.stdout + result.stderr
    assert unit.read_text() == text
    assert calls == ["--user daemon-reload"]
    assert "MIGRATED=0" in result.stdout


def test_bootstrap_never_writes_through_a_symlinked_qdrant_unit(tmp_path):
    elsewhere = tmp_path / "elsewhere.service"
    elsewhere.write_text(UNIT_TEMPLATE.format(memory="4G", oom="-500"))
    units = tmp_path / "units"
    units.mkdir()
    link = units / "qdrant.service"
    link.symlink_to(elsewhere)
    calls = tmp_path / "systemctl.calls"
    summary = tmp_path / "summary"
    script = (
        "set -euo pipefail\n"
        f"SYSTEMD_USER_DIR={str(units)!r}\n"
        f"SCRIPT_DIR={str(SCRIPTS)!r}\n"
        "SERVICES_UPDATED=0 GENESIS_MU_CHANGED=0\n"
        f"GENESIS_DEPLOY_SUMMARY={str(summary)!r}\n"
        f"systemctl() {{ printf '%s\\n' \"$*\" >> {str(calls)!r}; }}\n"
        "genesis_mu_summary() { printf '%s\\n' \"$*\" >> \"$GENESIS_DEPLOY_SUMMARY\"; }\n"
        + _bootstrap_qdrant_block()
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert elsewhere.read_text() == UNIT_TEMPLATE.format(memory="4G", oom="-500"), (
        "the migration wrote through a symlink"
    )
    assert link.is_symlink()
    assert (calls.read_text().splitlines() if calls.exists() else []) == ["--user daemon-reload"]


def test_bootstrap_without_a_qdrant_unit_creates_and_restarts_nothing(tmp_path):
    result, calls, unit, _summary = _run_bootstrap_block(tmp_path, None)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not unit.exists()
    assert calls == ["--user daemon-reload"]


def test_the_migration_is_shared_by_install_and_bootstrap_not_copied():
    """One implementation: install.sh and bootstrap.sh both call the lib, and
    neither carries its own copy of the legacy-default rewrites. update.sh is
    the caller that reaches bootstrap on the normal update path."""
    for script in (INSTALL, BOOTSTRAP):
        text = script.read_text()
        assert "lib/qdrant_unit.sh" in text, f"{script.name} does not source the shared lib"
        assert "genesis_qdrant_unit_migrate" in text
        assert "s/^MemoryMax=4G$/" not in text
        assert "s/^OOMScoreAdjust=-500$/" not in text
    assert '"$GENESIS_ROOT/scripts/bootstrap.sh"' in UPDATE.read_text()


def test_lib_reports_prefix_return_codes_and_leaves_current_values(tmp_path):
    """Direct lib control for install.sh's deeper indent and rc contract:
    0 = migrated, 1 = unchanged on the repeat call."""
    unit = tmp_path / "qdrant.service"
    unit.write_text(UNIT_TEMPLATE.format(memory="4G", oom="100"))
    script = (
        "set -euo pipefail\n"
        f"source {str(LIB)!r}\n"
        'GENESIS_QDRANT_UNIT_PREFIX="    "\n'
        f"_rc=0; genesis_qdrant_unit_migrate {str(unit)!r} || _rc=$?\n"
        'echo "first rc=$_rc migrated=$GENESIS_QDRANT_MIGRATED"\n'
        f"_rc=0; genesis_qdrant_unit_migrate {str(unit)!r} || _rc=$?\n"
        'echo "second rc=$_rc migrated=$GENESIS_QDRANT_MIGRATED"\n'
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "first rc=0 migrated=1" in result.stdout
    assert "second rc=1 migrated=0" in result.stdout
    assert "    ~ qdrant.service MemoryMax 4G -> 25% (portable)" in result.stdout
    assert unit.read_text() == UNIT_TEMPLATE.format(memory="25%", oom="100")


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory write permission")
def test_lib_reports_rc2_and_changes_nothing_when_the_unit_dir_is_unwritable(tmp_path):
    unit_dir = tmp_path / "units"
    unit_dir.mkdir()
    unit = unit_dir / "qdrant.service"
    original = UNIT_TEMPLATE.format(memory="4G", oom="-500")
    unit.write_text(original)
    script = (
        "set -euo pipefail\n"
        f"source {str(LIB)!r}\n"
        f"_rc=0; genesis_qdrant_unit_migrate {str(unit)!r} || _rc=$?\n"
        'echo "rc=$_rc migrated=$GENESIS_QDRANT_MIGRATED"\n'
    )
    unit_dir.chmod(0o500)
    try:
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    finally:
        unit_dir.chmod(0o700)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "rc=2 migrated=0" in result.stdout
    assert "WARNING: could not migrate qdrant.service" in result.stdout
    assert unit.read_text() == original
