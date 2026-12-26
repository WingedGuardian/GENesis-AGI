#!/usr/bin/env python3
"""Install the qualified Linux x64 harness packages without replacing user launchers."""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import hashlib
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

SCRIPTS = Path(__file__).resolve().parents[1]
NATIVE_CODEX_CONFIG = "check_for_update_on_startup=false"
VERSION_PATTERN = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]+)?")
REQUIRED_BINARIES = {
    "codex": {"codex", "codex-code-mode-host"},
    "agy": {"antigravity"},
}


@dataclass(frozen=True)
class Pin:
    name: str
    version: str
    url: str
    archive_sha512: str
    binaries: dict[str, str]
    member_dir: str
    executable: str

    def __post_init__(self) -> None:
        if (not isinstance(self.version, str) or not VERSION_PATTERN.fullmatch(self.version)
                or not isinstance(self.url, str) or not self.url.startswith("https://")
                or not isinstance(self.archive_sha512, str)
                or not re.fullmatch(r"[0-9a-f]{128}", self.archive_sha512)):
            raise ValueError(f"invalid {self.name} version, source URL or archive digest")
        if (
            not isinstance(self.binaries, dict)
            or self.binaries.keys() != REQUIRED_BINARIES[self.name]
            or any(not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                   for digest in self.binaries.values())
        ):
            raise ValueError(f"invalid {self.name} executable inventory")


def codex_pin() -> Pin:
    data = tomllib.loads((SCRIPTS / "ci/codex_qualification_pin.toml").read_text(encoding="utf-8"))
    version = data["version"]
    return Pin("codex", version, f"https://registry.npmjs.org/@openai/codex/-/codex-{version}-linux-x64.tgz",
               data["archive_sha512"], data["binaries"],
               "package/vendor/x86_64-unknown-linux-musl/bin", "codex")


def antigravity_pin() -> Pin:
    data = tomllib.loads((SCRIPTS / "lib/antigravity_pin.toml").read_text(encoding="utf-8"))
    return Pin("agy", data["version"], data["url"], data["archive_sha512"],
               data["binaries"], ".", "antigravity")


def managed_root(home: Path) -> Path:
    return (home / ".local/share/genesis/harnesses").resolve()


def release_dir(home: Path, pin: Pin) -> Path:
    return managed_root(home) / "releases" / pin.name / pin.version


def verify_binaries(directory: Path, pin: Pin) -> None:
    for name, expected in pin.binaries.items():
        path = directory / name
        if path.is_symlink() or not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError(f"missing or invalid {pin.name} executable {name}")
        with path.open("rb") as executable:
            if hashlib.file_digest(executable, "sha256").hexdigest() != expected:
                raise ValueError(f"{pin.name} executable digest mismatch for {name}")


def _stage_release(pin: Pin, staging: Path) -> Path:
    archive_path = staging / "package.tar.gz"
    with urllib.request.urlopen(pin.url, timeout=45) as response, archive_path.open("xb") as output:  # noqa: S310
        shutil.copyfileobj(response, output)
    with archive_path.open("rb") as archive_input:
        if hashlib.file_digest(archive_input, "sha512").hexdigest() != pin.archive_sha512:
            raise ValueError(f"{pin.name} archive digest mismatch")
    release = staging / "release"
    release.mkdir()
    members = {PurePosixPath(pin.member_dir) / name: name for name in pin.binaries}
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive:
            name = members.get(PurePosixPath(member.name))
            if name is None:
                continue
            if not member.isfile():
                raise ValueError(f"{pin.name} package member {name} is not a regular file")
            with archive.extractfile(member) as content, (release / name).open("xb") as output:
                shutil.copyfileobj(content, output)
            (release / name).chmod(0o755)
    verify_binaries(release, pin)
    return release


def _launcher_text(pin: Pin, release: Path) -> str:
    executable = shlex.quote(str(release / pin.executable))
    if pin.name == "codex":
        return f'#!/bin/sh\nexec {executable} --no-daemon -c {NATIVE_CODEX_CONFIG} "$@"\n'
    return f'#!/bin/sh\nexport AGY_CLI_DISABLE_AUTO_UPDATE=true\nexec {executable} "$@"\n'


def _verify_release(release: Path, pin: Pin) -> None:
    verify_binaries(release, pin)
    saved = release / "launch"
    if (saved.is_symlink() or not saved.is_file() or not os.access(saved, os.X_OK)
            or saved.read_text(encoding="utf-8") != _launcher_text(pin, release)):
        raise ValueError(f"{pin.name} managed release launcher has changed")


def _selected_launch(launcher: Path, release_parent: Path) -> Path | None:
    if launcher.parent.resolve() != launcher.parent or not launcher.is_symlink():
        return None
    target = launcher.readlink()
    release = target.parent
    if (
        target.name == "launch" and release.parent == release_parent
        and VERSION_PATTERN.fullmatch(release.name) and release.resolve() == release
    ):
        return target
    return None


def _exchange_directories(first: Path, second: Path) -> None:
    """Exchange two existing directories atomically on Linux."""
    try:
        exchange = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise OSError("atomic harness repair requires renameat2") from exc
    exchange.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    exchange.restype = ctypes.c_int
    at_fdcwd, rename_exchange = -100, 2
    if exchange(at_fdcwd, os.fsencode(first), at_fdcwd, os.fsencode(second), rename_exchange):
        code = ctypes.get_errno()
        raise OSError(code, f"atomic harness repair failed: {os.strerror(code)}")


def _publish_release(stage: Path, release: Path) -> None:
    if not release.is_dir():
        stage.rename(release)
        return
    # Keep both sides outside temporary cleanup before the exchange. Even
    # termination immediately after it must preserve the damaged directory.
    archive = release.parent / f".damaged-{uuid.uuid4().hex}"
    archive.mkdir(mode=0o700)
    other = archive / release.name
    staged = stage.stat()
    try:
        stage.rename(other)
        _exchange_directories(other, release)
    except OSError:
        # Only return our own unpublished copy to temporary cleanup.
        if other.exists() and os.path.samestat(staged, other.lstat()):
            other.rename(stage)
        with suppress(OSError):
            archive.rmdir()
        raise


def align(home: Path, pin: Pin) -> Path:
    root = managed_root(home)
    release = release_dir(home, pin)
    launcher = root / "bin" / pin.name
    public = home / ".local/bin" / pin.name
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / "align.lock"
    if lock_path.is_symlink():
        raise ValueError("managed harness lock is a symlink")
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if launcher.parent.resolve() != launcher.parent:
            raise ValueError("managed harness bin directory is a symlink")
        launcher.parent.mkdir(exist_ok=True)
        current = _selected_launch(launcher, release.parent)
        if os.path.lexists(launcher) and current is None:
            raise ValueError(f"{pin.name} managed launcher is occupied")
        if release.resolve() != release:
            raise ValueError(f"{pin.name} release path is a symlink")
        try:
            _verify_release(release, pin)
        except (OSError, ValueError):
            release.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=release.parent, prefix=".install-") as temporary:
                stage = _stage_release(pin, Path(temporary))
                (stage / "launch").write_text(_launcher_text(pin, release), encoding="utf-8")
                (stage / "launch").chmod(0o755)
                _publish_release(stage, release)
        selected = release / "launch"
        if current != selected:
            with tempfile.TemporaryDirectory(dir=launcher.parent, prefix=".select-") as temporary:
                link = Path(temporary) / pin.name
                link.symlink_to(selected)
                link.replace(launcher)
        # The canonical managed path always exists after alignment. A public
        # alias is only installed where no existing program owns that name.
        if shutil.which(pin.name) is None and not os.path.lexists(public):
            public.parent.mkdir(parents=True, exist_ok=True)
            with suppress(FileExistsError):
                public.symlink_to(launcher)
    return launcher


def _installed_version(command: Path) -> str:
    try:
        result = subprocess.run([str(command), "--version"], check=True, capture_output=True,
                                text=True, timeout=5, env={**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"})
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return "unknown"
    reported = result.stdout.strip().removeprefix("codex-cli ")
    return reported if VERSION_PATTERN.fullmatch(reported) else "unknown"


def report_status(home: Path, pin: Pin, *, probe_unmanaged: bool = False) -> str:
    root = managed_root(home)
    managed = root / "bin" / pin.name
    selected = shutil.which(pin.name)
    managed_version = "absent"
    target = _selected_launch(managed, release_dir(home, pin).parent)
    if os.path.lexists(managed):
        managed_version = "unverified"
        release = release_dir(home, pin)
        if target == release / "launch":
            with suppress(OSError, ValueError):
                _verify_release(release, pin)
                managed_version = pin.version
        elif target is not None and target.is_file() and not target.is_symlink():
            managed_version = f"{target.parent.name} (different pin)"
    if not selected:
        path_state = "absent"
    elif target is not None and managed.is_file() and Path(selected).resolve() == managed.resolve():
        path_state = "managed"
    elif probe_unmanaged and Path(selected).resolve() != managed.resolve():
        path_state = f"unmanaged {_installed_version(Path(selected))}"
    else:
        path_state = "unmanaged"
    return f"{pin.name} pin {pin.version}, managed {managed_version}, PATH {path_state}"


def _exec_codex(args: list[str]) -> int:
    """Dispatch without installing a release or running a PATH command."""
    if os.environ.get("GENESIS_CC_SESSION") != "1":
        print("Refusing unmarked Codex dispatch", file=sys.stderr)
        return 1
    try:
        pin = codex_pin()
        home = Path.home().resolve()
        release = release_dir(home, pin)
        selected = _selected_launch(managed_root(home) / "bin/codex", release.parent)
        if selected != release / "launch":
            raise ValueError("managed Codex selection does not match pin")
        verify_binaries(release, pin)
        binary = str(release / pin.executable)
        argv = [binary, "--no-daemon", "-c", NATIVE_CODEX_CONFIG, "exec", *args]
        os.execv(binary, argv)  # noqa: S606 - absolute executable verified above
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        print(f"Managed Codex unavailable: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    if sys.argv[1:2] == ["--exec-codex"]:
        return _exec_codex(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--status", action="store_true", help="report versions without installing")
    parser.add_argument("--antigravity", action="store_true", help="install Antigravity on this host")
    args = parser.parse_args()
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        print("Genesis harness pins require Linux x86-64. Existing CLI installs are unmanaged.")
        return 0
    home = Path.home().resolve()
    if args.status and os.path.lexists(home / ".genesis/harness_pins_pending"):
        print("Full-update harness check pending. Run the updater with a healthy server to retry.")
    agy_wanted = (args.antigravity or os.environ.get("GENESIS_INSTALL_ANTIGRAVITY") == "1"
                  or shutil.which("agy") or (home / ".local/bin/agy").exists()
                  or (managed_root(home) / "releases/agy").is_dir())
    failed = False
    for name, load_pin, wanted in (("codex", codex_pin, True), ("agy", antigravity_pin, agy_wanted)):
        if not args.status and not wanted:
            continue
        pin = None
        try:
            pin = load_pin()
            if not args.status:
                align(home, pin)
            print(report_status(home, pin, probe_unmanaged=args.status))
        except (KeyError, OSError, ValueError, tarfile.TarError) as exc:
            print(f"WARNING: {name} harness check incomplete ({exc})", file=sys.stderr)
            if pin is not None and not args.status:
                with suppress(OSError, ValueError):
                    print(report_status(home, pin))
            failed = True
    return int(failed)


if __name__ == "__main__":
    # Let the updater's timeout unwind temporary downloads on SIGTERM.
    signal.signal(signal.SIGTERM, lambda signum, _: sys.exit(128 + signum))
    raise SystemExit(main())
