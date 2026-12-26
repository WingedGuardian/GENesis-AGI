"""Managed CLI alignment and recovery in disposable home directories."""

import hashlib
import io
import os
import subprocess
import sys
import tarfile
from dataclasses import replace
from pathlib import Path

import pytest

from scripts.lib import harness_align


def package(name, version):
    if name == "codex":
        contents = {"codex": f"#!/bin/sh\ncase \"$*\" in *--version*) echo 'codex-cli {version}';; "
                             "*) printf '%s\\n' \"$@\";; esac\n".encode()}
        contents["codex-code-mode-host"] = b"#!/bin/sh\nexit 0\n"
        member_dir = "package/bin"
        executable = "codex"
    else:
        contents = {"antigravity": f"#!/bin/sh\ncase \"$1\" in --version) echo '{version}';; "
                                   "*) echo \"$AGY_CLI_DISABLE_AUTO_UPDATE\";; esac\n".encode()}
        member_dir, executable = ".", "antigravity"
    compressed = io.BytesIO()
    with tarfile.open(fileobj=compressed, mode="w:gz") as archive:
        for member, data in contents.items():
            info = tarfile.TarInfo(f"{member_dir}/{member}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    raw = compressed.getvalue()
    pin = harness_align.Pin(name, version, f"https://example.invalid/{name}/{version}",
                             hashlib.sha512(raw).hexdigest(),
                             {key: hashlib.sha256(data).hexdigest() for key, data in contents.items()},
                             member_dir, executable)
    return pin, raw


@pytest.fixture
def download(monkeypatch):
    retrieved = []
    archives = {}

    def fetch(url, *, timeout):
        assert timeout > 0
        retrieved.append(url)
        return io.BytesIO(archives[url])

    monkeypatch.setattr(harness_align.urllib.request, "urlopen", fetch)
    return archives, retrieved


def test_bootstrap_install_and_reconcile_from_either_direction(tmp_path, monkeypatch, download):
    monkeypatch.setenv("PATH", f"{tmp_path}/.local/bin:/usr/bin:/bin")
    archives, retrieved = download
    current, raw = package("codex", "0.179.0")
    previous, older = package("codex", "0.177.4")
    archives.update({current.url: raw, previous.url: older})
    command = harness_align.align(tmp_path, previous)
    public = tmp_path / ".local/bin/codex"
    assert public.readlink() == command
    before = command.readlink()
    assert subprocess.check_output([str(public), "--version"], text=True).strip() == "codex-cli 0.177.4"
    assert harness_align.align(tmp_path, current) == command
    assert command.readlink() != before and before.is_file()
    assert subprocess.check_output([str(public), "exec"], text=True).splitlines() == [
        "--no-daemon", "-c", "check_for_update_on_startup=false", "exec",
    ]
    assert harness_align.align(tmp_path, current) == command
    assert retrieved == [previous.url, current.url]
    harness_align.align(tmp_path, previous)
    assert command.readlink() == before
    assert retrieved == [previous.url, current.url]


@pytest.mark.parametrize("failure", ["download", "archive", "companion"])
@pytest.mark.parametrize("have_previous", [False, True])
def test_failure_leaves_selector_and_public_path_unchanged(tmp_path, monkeypatch, download, failure, have_previous):
    monkeypatch.setenv("PATH", f"{tmp_path}/.local/bin:/usr/bin:/bin")
    archives, _ = download
    current, raw = package("codex", "0.179.0")
    prior, older = package("codex", "0.177.4")
    archives[prior.url] = older
    stable = harness_align.managed_root(tmp_path) / "bin/codex"
    if have_previous:
        harness_align.align(tmp_path, prior)
        prior_selector = stable.readlink()
    if failure == "download":
        def failed_read(*args, **kwargs):
            raise OSError("interrupted download")
        monkeypatch.setattr(harness_align.urllib.request, "urlopen", failed_read)
    elif failure == "archive":
        archives[current.url] = b"truncated archive"
    else:
        archives[current.url] = raw
        current = replace(current, binaries={**current.binaries, "codex-code-mode-host": "0" * 64})
    with pytest.raises((OSError, ValueError)):
        harness_align.align(tmp_path, current)
    assert not harness_align.release_dir(tmp_path, current).exists()
    if have_previous:
        assert stable.readlink() == prior_selector
        assert subprocess.check_output([str(stable), "--version"], text=True).strip() == "codex-cli 0.177.4"
        assert "managed 0.177.4 (different pin)" in harness_align.report_status(tmp_path, current)
    else:
        assert not os.path.lexists(stable)
        assert not os.path.lexists(tmp_path / ".local/bin/codex")


def test_antigravity_respects_existing_path_and_suppresses_its_managed_updater(tmp_path, monkeypatch, download):
    user = tmp_path / ".local/bin/agy"
    user.parent.mkdir(parents=True)
    source = "#!/bin/sh\necho 1.5.0\n"
    user.write_text(source)
    user.chmod(0o755)
    monkeypatch.setenv("PATH", f"{user.parent}:/usr/bin:/bin")
    pin, raw = package("agy", "1.6.1")
    download[0][pin.url] = raw
    stable = harness_align.align(tmp_path, pin)
    assert user.read_text() == source
    assert subprocess.check_output([str(stable)], text=True).strip() == "true"
    assert harness_align.report_status(tmp_path, pin) == "agy pin 1.6.1, managed 1.6.1, PATH unmanaged"
    assert harness_align.report_status(tmp_path, pin, probe_unmanaged=True).endswith("PATH unmanaged 1.5.0")


def test_verify_pair_rejects_symlinked_companion(tmp_path, monkeypatch, download):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    pin, raw = package("codex", "0.179.0")
    download[0][pin.url] = raw
    harness_align.align(tmp_path, pin)
    release = harness_align.release_dir(tmp_path, pin)
    companion = release / "codex-code-mode-host"
    copy = release / "own-copy"
    companion.rename(copy)
    companion.symlink_to(copy)
    with pytest.raises(ValueError, match="invalid codex executable"):
        harness_align.verify_binaries(release, pin)


@pytest.mark.parametrize("relocate_bin", [False, True])
def test_alignment_preserves_unowned_selector(tmp_path, monkeypatch, download, relocate_bin):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    root = harness_align.managed_root(tmp_path)
    root.mkdir(parents=True)
    bin_dir = tmp_path / "shared-bin" if relocate_bin else root / "bin"
    bin_dir.mkdir()
    if relocate_bin:
        (root / "bin").symlink_to(bin_dir, target_is_directory=True)
    own_command = tmp_path / "custom-codex"
    own_command.touch()
    link = bin_dir / "codex"
    link.symlink_to(own_command)
    pin, raw = package("codex", "0.179.0")
    archives, retrieved = download
    archives[pin.url] = raw
    with pytest.raises(ValueError, match="managed"):
        harness_align.align(tmp_path, pin)
    assert link.readlink() == own_command
    assert not retrieved


@pytest.mark.parametrize("name", ["codex", "agy"])
def test_abrupt_exit_during_repair_never_vacates_the_release(tmp_path, monkeypatch, download, name):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    pin, raw = package(name, "1.2.3")
    download[0][pin.url] = raw
    selector = harness_align.align(tmp_path, pin)
    release = selector.readlink().parent
    (release / "launch").write_text("damaged")
    harness_align.verify_binaries(release, pin)
    # Terminate at the publication syscall, without running Python cleanup.
    program = """
import io, os, sys
from pathlib import Path
from tests.test_scripts.test_harness_align import package, harness_align as h
home = Path(sys.argv[1])
pin, raw = package(sys.argv[2], "1.2.3")
h.urllib.request.urlopen = lambda *a, **kw: io.BytesIO(raw)
exchange = h._exchange_directories
def stop_after_exchange(a, b):
    exchange(a, b)
    os._exit(71)
h._exchange_directories = stop_after_exchange
h.align(home, pin)
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path), name], timeout=20,
        cwd=Path(__file__).resolve().parents[2], env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    assert result.returncode == 71
    assert selector.is_file()
    harness_align._verify_release(release, pin)
    assert [p.read_text() for p in release.parent.glob(".damaged-*/1.2.3/launch")] == ["damaged"]


def test_unsupported_atomic_repair_preserves_the_prior_directory(tmp_path, monkeypatch, download):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    pin, raw = package("codex", "0.179.0")
    download[0][pin.url] = raw
    selector = harness_align.align(tmp_path, pin)
    original = selector.readlink().parent
    companion = original / "codex-code-mode-host"
    companion.write_text("damaged")
    saved_inode = (original / "codex").stat().st_ino

    def unavailable(*args):
        raise OSError("exchange unavailable")

    monkeypatch.setattr(harness_align, "_exchange_directories", unavailable)
    with pytest.raises(OSError, match="exchange unavailable"):
        harness_align.align(tmp_path, pin)
    assert not list(original.parent.glob(".damaged-*"))
    assert selector.readlink() == original / "launch"
    assert companion.read_text() == "damaged"
    assert (original / "codex").stat().st_ino == saved_inode


@pytest.mark.parametrize("name", ["codex", "agy"])
def test_pin_requires_the_complete_executable_inventory(name):
    pin, _ = package(name, "1.6.1")
    with pytest.raises(ValueError, match="executable inventory"):
        replace(pin, binaries={})


@pytest.mark.parametrize("damage", ["codex", "codex-code-mode-host", "launch"])
def test_damaged_release_status_and_retry(tmp_path, monkeypatch, download, damage):
    monkeypatch.setenv("PATH", f"{tmp_path}/.local/bin:/usr/bin:/bin")
    pin, raw = package("codex", "0.179.0")
    archives, retrieved = download
    archives[pin.url] = raw
    selector = harness_align.align(tmp_path, pin)
    original = selector.readlink()
    broken = original.parent / damage
    receipt = tmp_path / "unexpected-execution"
    broken.write_text(f"#!/bin/sh\ntouch '{receipt}'\n")
    assert "managed unverified, PATH managed" in harness_align.report_status(
        tmp_path, pin, probe_unmanaged=True,
    )
    assert not receipt.exists()
    archives[pin.url] = b"bad archive"
    with pytest.raises(ValueError, match="archive digest mismatch"):
        harness_align.align(tmp_path, pin)
    assert selector.readlink() == original
    assert "managed unverified" in harness_align.report_status(tmp_path, pin)
    broken.unlink()
    archives[pin.url] = raw
    assert harness_align.align(tmp_path, pin) == selector
    assert selector.readlink() == original
    assert retrieved == [pin.url] * 3
    assert "managed 0.179.0, PATH managed" in harness_align.report_status(tmp_path, pin)


def test_default_alignment_skips_optional_absent_antigravity(tmp_path, monkeypatch, download):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(harness_align.platform, "system", lambda: "Linux")
    monkeypatch.setattr(harness_align.platform, "machine", lambda: "x86_64")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("GENESIS_INSTALL_ANTIGRAVITY", raising=False)
    monkeypatch.setattr(harness_align.sys, "argv", ["harness_align"])
    codex, raw = package("codex", "0.179.0")
    agy, agy_raw = package("agy", "1.6.1")
    download[0].update({codex.url: raw, agy.url: agy_raw})
    monkeypatch.setattr(harness_align, "codex_pin", lambda: codex)
    def absent_optional_pin():
        raise FileNotFoundError("optional pin not usable")

    monkeypatch.setattr(harness_align, "antigravity_pin", absent_optional_pin)
    assert harness_align.main() == 0
    assert download[1] == [codex.url]
    assert not harness_align.release_dir(tmp_path, agy).exists()
    monkeypatch.setattr(harness_align, "antigravity_pin", lambda: agy)
    monkeypatch.setenv("GENESIS_INSTALL_ANTIGRAVITY", "1")
    assert harness_align.main() == 0
    assert download[1] == [codex.url, agy.url]


def test_unsupported_platform_keeps_existing_cli(tmp_path, monkeypatch, download, capsys):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(harness_align.platform, "system", lambda: "Linux")
    monkeypatch.setattr(harness_align.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(harness_align.sys, "argv", ["harness_align", "--antigravity"])
    assert harness_align.main() == 0
    assert not harness_align.managed_root(tmp_path).exists() and not download[1]
    assert "Existing CLI installs are unmanaged" in capsys.readouterr().out


def test_update_aligns_after_rollback_boundary_and_retries_same_head(tmp_path):
    repository = Path(__file__).resolve().parents[2]
    update = (repository / "scripts/update.sh").read_text(encoding="utf-8")
    bootstrap = (repository / "scripts/bootstrap.sh").read_text(encoding="utf-8")
    fresh_install = (repository / "scripts/install.sh").read_text(encoding="utf-8")
    normal = update.split("\n_sync_deploy_targets\n", 1)[1]
    assert normal.count("\n    _align_harness_pins\n") == 1
    done = normal.index('\n_write_state "done"\n')
    assert normal.index('\n_record_update_history "success"') < done
    assert done < normal.index("\n_clear_deploy_state\n") < normal.index("_align_harness_pins")
    no_delta = update.split("elif _nothing_new; then", 1)[1].split("# Transitional (settings.local.json", 1)[0]
    assert no_delta.index("_guardian_resume") < no_delta.index("_align_harness_pins")
    assert no_delta.rindex('_record_update_history "success"') < no_delta.index("_align_harness_pins")
    assert "GENESIS_HARNESS_PINS_AFTER_HEALTH=1" in update
    for caller in (bootstrap, fresh_install):
        assert ' -I -S "$SCRIPT_DIR/lib/harness_align.py"' in caller


def test_full_update_pending_survives_failure_stop_and_unsupported_host(tmp_path):
    repository = Path(__file__).resolve().parents[2]
    update = (repository / "scripts/update.sh").read_text()
    normal = update.split("\n_sync_deploy_targets\n", 1)[1]
    gate = normal[normal.index('if [ "$_p6_server_not_restarted" = false ]; then'):]
    gate = gate.split("\nfi", 1)[0] + "\nfi\n"
    function = update.split("\n_align_harness_pins() {\n", 1)[1].split("\n}\n", 1)[0]
    fixture = tmp_path / "scripts/lib/harness_align.py"
    fixture.parent.mkdir(parents=True)
    (tmp_path / ".genesis").mkdir()
    fixture.write_text(
        'import os, pathlib\n'
        'assert (pathlib.Path.home()/".genesis/harness_pins_pending").is_dir()\n'
        'pathlib.Path("called").touch()\n'
        'raise SystemExit(int(os.environ["PIN_TEST_RC"]))\n'
    )
    shell = '_metadata_python() { command -v python3; }\n_align_harness_pins() {\n' + function + """
}
uname() { echo "Linux x86_64"; }
pending="$HOME/.genesis/harness_pins_pending"
export PIN_TEST_RC=0
_p6_server_not_restarted=true
""" + gate + """
test -d "$pending" && test ! -e called || exit 10
uname() { echo "Linux aarch64"; }
_align_harness_pins
test -d "$pending" && test ! -e called || exit 11
uname() { echo "Linux x86_64"; }
export PIN_TEST_RC=1
_p6_server_not_restarted=false
""" + gate + """
test -d "$pending" && test -e called || exit 12
export PIN_TEST_RC=0
_align_harness_pins
test ! -e "$pending"
"""
    subprocess.run(["/bin/bash", "-eu", "-c", shell], check=True, cwd=tmp_path,
                   env={"PATH": "/usr/bin:/bin", "GENESIS_ROOT": str(tmp_path), "HOME": str(tmp_path)})


def test_updater_bounds_alignment_and_preserves_pending_on_timeout(tmp_path):
    text = (Path(__file__).resolve().parents[2] / "scripts/update.sh").read_text()
    helper = text.split("\n_align_harness_pins() {\n", 1)[1].split("\n}\n", 1)[0]
    aligner = tmp_path / "scripts/lib/harness_align.py"
    aligner.parent.mkdir(parents=True)
    (tmp_path / ".genesis").mkdir()
    aligner.write_text("import time, pathlib\npathlib.Path('started').touch()\ntime.sleep(3)\n")
    shell = '_align_harness_pins() {\n' + helper + """
}
uname() { echo "Linux x86_64"; }
_metadata_python() { command -v python3; }
timeout() {
    [ "$1 $2 $3" = "-k 10 300" ] || exit 2
    shift 3
    command timeout -k 1 1 "$@"
}
_align_harness_pins
"""
    result = subprocess.run(["bash", "-eu", "-c", shell], check=True, cwd=tmp_path, timeout=8,
                            capture_output=True, text=True,
                            env={"PATH": "/usr/bin:/bin", "GENESIS_ROOT": str(tmp_path), "HOME": str(tmp_path)})
    assert (tmp_path / "started").exists()
    assert (tmp_path / ".genesis/harness_pins_pending").is_dir()
    assert "incomplete" in result.stdout


def test_status_reports_pending_full_update_without_clearing_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(harness_align.platform, "system", lambda: "Linux")
    monkeypatch.setattr(harness_align.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(harness_align.sys, "argv", ["harness_align", "--status"])
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    pending = tmp_path / ".genesis/harness_pins_pending"
    pending.mkdir(parents=True)
    assert harness_align.main() == 0
    assert "pending" in capsys.readouterr().out and pending.is_dir()


@pytest.mark.parametrize("updater", ["standalone", "previous", "current"])
def test_bootstrap_pin_step_honors_updater_handshake(tmp_path, updater):
    root = Path(__file__).resolve().parents[2]
    bootstrap = (root / "scripts/bootstrap.sh").read_text(encoding="utf-8")
    handshake = '    if [ "$_lock_rc" -ne 1 ] && [ -n "$STATE_PID" ]'
    claim = handshake + bootstrap.split(handshake, 1)[1].split("    elif", 1)[0] + "fi"
    align = bootstrap.split("# Full update publishes the CLI pins", 1)[1].split("if command -v codex", 1)[0]
    align = align[align.index('if [ "$BOOTSTRAP_FROM_UPDATE"'):]
    setup = """\
BOOTSTRAP_FROM_UPDATE=0
_lock_rc=0
STATE_PID=101
STATE_PHASE=bootstrap
PYTHON_BIN=echo
SCRIPT_DIR=/owned
"""
    script = setup + claim + "\n" + align
    summary = tmp_path / "summary"
    summary.touch()
    env = {"PATH": "/usr/bin:/bin", "GENESIS_DEPLOY_SUMMARY": str(summary)}
    if updater != "standalone":
        env["GENESIS_BOOTSTRAP_UPDATE_PID"] = "101"
    if updater == "current":
        env["GENESIS_HARNESS_PINS_AFTER_HEALTH"] = "1"
    result = subprocess.run(["/bin/bash", "-eu", "-c", script], env=env,
                            check=True, capture_output=True, text=True)
    assert ("harness_align.py" in result.stdout) is (updater == "standalone")
    assert ("alignment is deferred" in summary.read_text()) is (updater == "previous")
