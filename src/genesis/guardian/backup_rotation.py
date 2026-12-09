"""Rotate a protected backup payload without staging plaintext on disk."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Callable
from functools import partial
from pathlib import Path

from genesis.env import genesis_home
from genesis.guardian.cred_integrity import (
    _backup_passphrase_value,
    _DecryptError,
    _gpg_password,
    decrypt_backup_stream,
    read_backup_escrow,
)
from genesis.guardian.credential_bridge import (
    _CONTAINER_SHARED_DIR,
    _MIRROR_SRC_SUBDIRS,
    _MIRROR_STAMP,
    _is_vault_archive,
    _same_ciphertext,
    credential_mirror_lock,
)
from genesis.util.atomic import atomic_write_text

_ROTATION_ESCROW = "backup_rotation_passphrase.env"
_ROTATION_VERIFIED = "backup_rotation.passphrase.verified"
_SETTINGS_ID = "GENESIS_BACKUP_ROTATION_SETTINGS_ID="
_SETTINGS_WITHOUT_KEY = b"GENESIS_BACKUP_ROTATION_SETTINGS_WITHOUT_KEY="


class RotationPending(ValueError):
    """An active backup or prior rotation still owns the passphrase."""


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def stage_rotation_credential(
    escrow: Path, password: str, *, require_guardian: bool | None = None,
    settings_file: Path | None = None, replace: bool = False,
) -> None:
    """Publish a private, durable key before its first ciphertext can replace anything."""
    _gpg_password(password)
    identity = None
    unconfigured = None
    if settings_file is not None:
        identity = _settings_identity(settings_file)
        settings = settings_file.read_bytes()
        if _backup_passphrase_value(settings) is None:
            unconfigured = _settings_without_key(settings)
    if not replace and (escrow.exists() or escrow.is_symlink()):
        raise FileExistsError(escrow)
    # The caller holds the credential's writer lock. A crashed staging file
    # has a reserved name and is swept by the next writer or backup.
    stage = escrow.with_name(f".{escrow.name}.pending")
    stage.unlink(missing_ok=True)
    fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(f"GENESIS_BACKUP_PASSPHRASE={password}\n")
            if require_guardian is not None:
                stream.write(f"GENESIS_BACKUP_ROTATION_ID={os.urandom(16).hex()}\n")
                stream.write(f"GENESIS_BACKUP_ROTATION_GUARDIAN={int(require_guardian)}\n")
            if identity is not None:
                stream.write(identity + "\n")
            if unconfigured is not None:
                stream.write(unconfigured.decode("ascii") + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stage, escrow)
        _sync_directory(escrow.parent)
    finally:
        stage.unlink(missing_ok=True)


def rotation_state(path: Path) -> tuple[str | None, bool]:
    try:
        lines = path.read_text(encoding="utf-8").split("\n")
    except FileNotFoundError:
        return None, False
    token = next((line.partition("=")[2] for line in lines if line.startswith("GENESIS_BACKUP_ROTATION_ID=")), None)
    if token is not None and not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid backup rotation identity")
    return token, "GENESIS_BACKUP_ROTATION_GUARDIAN=1" in lines


def rotation_marker(token: str, password: bytes, phase: str) -> str:
    return token + " " + _generation_mac(password, bytes.fromhex(token), phase.encode("ascii"))


def published_rotation(escrow: Path, receipt: Path, password: bytes, *, publish: bool) -> bool:
    """Remember that both configured backup destinations accepted this rotation."""
    token, _ = rotation_state(escrow)
    if token is None:
        return False
    marker = rotation_marker(token, password, "published")
    directory = receipt.parent
    if publish:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        mode = directory.lstat()
        if not stat.S_ISDIR(mode.st_mode) or mode.st_uid != os.geteuid() or mode.st_mode & 0o077:
            raise ValueError("Backup rotation receipt directory is not private")
        if publish:
            atomic_write_text(receipt, marker + "\n", encoding="utf-8")
            _sync_directory(directory)
            return True
        return receipt.read_text(encoding="utf-8").strip() == marker
    except FileNotFoundError:
        return False


@contextlib.contextmanager
def backup_restore_lock(mode: int):
    """Serialize with either path used by a backup started before dotenv loads."""
    roots = {genesis_home(), Path.home() / ".genesis"}
    with contextlib.ExitStack() as stack:
        for root in sorted({root.resolve() for root in roots}):
            lock = root / "locks" / "backup-restore.lock"
            lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            handle = stack.enter_context(lock.open("ab"))
            fcntl.flock(handle, mode | fcntl.LOCK_NB)
        yield


@contextlib.contextmanager
def prepare_rotation(obtain_current, requested: str, *, settings_file: Path | None = None):
    """Keep the old passphrase recoverable before changing the live setting."""
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(backup_restore_lock(fcntl.LOCK_EX))
        except BlockingIOError as exc:
            raise RotationPending("Wait for the running backup or restore before changing its passphrase.") from exc
        current = obtain_current()
        rotating = bool(current and current != requested)
        escrow = _CONTAINER_SHARED_DIR / "guardian" / _ROTATION_ESCROW
        active = escrow.with_name("backup_passphrase.env")
        pending = escrow.exists()
        if rotating or pending:
            escrow.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                stack.enter_context(credential_mirror_lock(escrow.parent))
            except BlockingIOError as exc:
                raise RotationPending("Wait for Guardian to finish copying the credential mirror.") from exc
        repair_escrow = False
        if pending:
            if not current:
                raise RotationPending("Recover the live passphrase before resuming its pending rotation.")
            prior = _backup_passphrase_value(escrow.read_bytes(), escrow=True)
            if not prior:
                raise RotationPending("The pending passphrase rotation escrow must be repaired.")
            if prior != current:
                if rotating:
                    raise RotationPending("Verify the pending passphrase rotation before starting another.")
                # An explicit retry of the committed setting can finish a write
                # interrupted after secrets.env changed and before escrow advanced.
                try:
                    active_passphrase = _backup_passphrase_value(active.read_bytes(), escrow=True)
                except FileNotFoundError:
                    active_passphrase = None
                repair_escrow = active_passphrase != requested
        elif rotating:
            require_guardian = (escrow.parent / "creds-mirror").exists() or (
                Path.home() / ".genesis" / "guardian_remote.yaml"
            ).is_file()
            stage_rotation_credential(
                escrow, current, require_guardian=require_guardian, settings_file=settings_file,
            )
        try:
            yield rotating or repair_escrow
        except BaseException:
            if rotating and settings_file is not None:
                with contextlib.suppress(OSError, ValueError):
                    reconcile_uncommitted_rotation(escrow, settings_file, _gpg_password(current))
            raise
        if rotating or repair_escrow:
            # The backup lock stays held until the new key is durable in the
            # ordinary recovery escrow. The separate stage preserves the old one.
            stage_rotation_credential(active, requested, replace=True)


def reconcile_uncommitted_rotation(escrow: Path, settings: Path, password: bytes) -> bool:
    """Discard a redundant stage only while both writers are locked."""
    try:
        identity = _settings_identity(settings)
        stage = escrow.read_bytes()
        persisted = settings.read_bytes()
    except FileNotFoundError:
        return False
    prior = _backup_passphrase_value(stage, escrow=True)
    metadata = stage.split(b"\n")
    if identity.encode("ascii") not in metadata or not prior or _gpg_password(prior) != password:
        return False
    configured = _backup_passphrase_value(persisted)
    if configured is None and _settings_without_key(persisted) not in metadata:
        return False
    if configured is not None and _gpg_password(configured) != password:
        return False
    active = escrow.with_name("backup_passphrase.env")
    try:
        fd = os.open(active, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return False
        recoverable = _backup_passphrase_value(stream.read(), escrow=True)
        if not recoverable or _gpg_password(recoverable) != password:
            return False
        os.fsync(stream.fileno())
    _sync_directory(escrow.parent)
    escrow.unlink()
    _sync_directory(escrow.parent)
    return True


def _settings_identity(settings: Path) -> str:
    # The atomic writer replaces the directory entry even if its old value
    # was a symlink, so the last path component must remain unresolved.
    entry = settings.parent.resolve(strict=True) / settings.name
    return _SETTINGS_ID + hashlib.sha256(os.fsencode(entry)).hexdigest()


def _settings_without_key(settings: bytes) -> bytes:
    return _SETTINGS_WITHOUT_KEY + hashlib.sha256(settings).hexdigest().encode("ascii")


def _authenticate(source: Path, password: bytes) -> None:
    with decrypt_backup_stream(source, password, scratch=source.parent):
        pass


def reencrypt_retained_payload(
    source: Path, previous: bytes, current: bytes,
    *, record_replacement: Callable[[Path], None] | None = None,
) -> bool:
    """Publish a verified current-key copy, or keep the exact original.

    Both passwords reach GPG on private descriptors. The prior ciphertext stays
    in place after either authentication failure and after an interrupted retry.
    Returns True only when the old ciphertext was replaced.
    """
    previous = _gpg_password(previous)
    current = _gpg_password(current)
    initial = source.lstat()
    if not stat.S_ISREG(initial.st_mode):
        raise ValueError("Backup rotation requires a regular ciphertext file")
    try:
        _authenticate(source, current)
    except _DecryptError:
        pass
    else:
        return False
    if previous == current:
        raise ValueError("The retained payload cannot be verified with the configured passphrase")

    stage_fd, staged = tempfile.mkstemp(dir=source.parent, prefix=f".genesis-partial.{os.getpid()}.")
    os.close(stage_fd)
    target = Path(staged)
    try:
        with os.fdopen(os.memfd_create("backup-rotation-passphrase", os.MFD_CLOEXEC), "w+b") as password_file:
            password_file.write(current)
            password_file.seek(0)
            with decrypt_backup_stream(source, previous, scratch=source.parent) as plaintext:
                result = subprocess.run(
                    ["gpg", "--no-options", "--batch", "--yes", "--no-symkey-cache",
                     "--pinentry-mode", "loopback", "--passphrase-fd", str(password_file.fileno()),
                     "--symmetric", "--cipher-algo", "AES256", "--output", str(target)],
                    stdin=plaintext, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    pass_fds=(password_file.fileno(),), timeout=1800,
                )
                if result.returncode:
                    raise ValueError("Backup rotation could not encrypt the retained payload")
        _authenticate(target, current)
        # Re-encryption changes the key, so a newer plaintext source must
        # still compare newer than the previous captured content.
        os.utime(target, ns=(initial.st_atime_ns, initial.st_mtime_ns))
        with target.open("rb") as verified:
            os.fsync(verified.fileno())
        latest = source.lstat()
        if (initial.st_dev, initial.st_ino, initial.st_size, initial.st_ctime_ns) != (
            latest.st_dev, latest.st_ino, latest.st_size, latest.st_ctime_ns,
        ):
            raise ValueError("The retained payload changed during rotation")
        if record_replacement is not None:
            record_replacement(target)
        os.replace(target, source)
        _sync_directory(source.parent)
        return True
    finally:
        with contextlib.suppress(FileNotFoundError):
            target.unlink()


def _payload_fingerprint(path: Path) -> list[int]:
    st = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("Retained backup path is not a regular file")
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def _retained_payloads(root: Path):
    def fail(error: OSError) -> None:
        raise error

    for section in ("transcripts", "memory", "eval", "identity", "user_config", "secrets", "creds", "data"):
        parent = root / section
        if parent.is_symlink():
            raise ValueError("Retained backup section is a symlink")
        if not parent.exists():
            continue
        if not parent.is_dir():
            raise ValueError("Retained backup section is not a directory")
        for directory, subdirs, files in os.walk(parent, onerror=fail):
            base = Path(directory)
            subdirs[:] = [
                name for name in subdirs
                if not (base / name).is_symlink()
                and not (section in {"identity", "user_config"} and base == parent and name == "unopenable")
            ]
            for filename in files:
                if filename.endswith(".gpg"):
                    yield base / filename


def _generation_mac(password: bytes, salt: bytes, data: bytes) -> str:
    import hashlib
    import hmac

    key = hashlib.scrypt(
        password, salt=b"Genesis retained backup generation v1\0" + salt,
        n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024,
    )
    return hmac.new(key, data, hashlib.sha256).hexdigest()


def load_generation(path: Path, password: bytes) -> dict | None:
    import hmac
    import json

    try:
        document = json.loads(path.read_bytes())
        if not isinstance(document, dict) or set(document) != {"salt", "mac", "payloads"}:
            return None
        salt = bytes.fromhex(document["salt"])
        payloads = document["payloads"]
        if len(salt) != 16 or not isinstance(payloads, dict):
            return None
        data = json.dumps(payloads, sort_keys=True, separators=(",", ":")).encode()
        if not hmac.compare_digest(document["mac"], _generation_mac(password, salt, data)):
            return None
        return payloads
    except (FileNotFoundError, ValueError, TypeError):
        return None


def verify_generation(
    root: Path, state: Path, current: bytes, previous: bytes | None,
    *, inventory_file: Path | None = None, receipts: Path | None = None,
) -> list[str]:
    """Verify retained ciphertext, skipping stable files from this generation."""
    import json

    known = load_generation(state, current) or {}
    if inventory_file is not None and receipts is not None:
        from genesis.guardian import backup_inventory

        proven = backup_inventory.retained_proofs(root, inventory_file, current, previous or b"")
    verified = {}
    gaps = []
    for payload in _retained_payloads(root):
        name = payload.relative_to(root).as_posix()
        try:
            fingerprint = _payload_fingerprint(payload)
            if known.get(name) != fingerprint:
                if previous is None:
                    _authenticate(payload, current)
                    rotated = False
                else:
                    receipt = None
                    if inventory_file is not None and receipts is not None:
                        receipt = partial(backup_inventory.record_rotation, receipts, name, payload, prior=proven.get(name))
                    rotated = reencrypt_retained_payload(payload, previous, current, record_replacement=receipt)
                confirmed = _payload_fingerprint(payload)
                if not rotated and fingerprint != confirmed:
                    raise ValueError("Backup payload changed during generation verification")
                fingerprint = confirmed
            verified[name] = fingerprint
        except (OSError, ValueError, subprocess.TimeoutExpired):
            gaps.append(name)
    salt = os.urandom(16)
    data = json.dumps(verified, sort_keys=True, separators=(",", ":")).encode()
    envelope = {"salt": salt.hex(), "mac": _generation_mac(current, salt, data), "payloads": verified}
    atomic_write_text(state, json.dumps(envelope), encoding="utf-8")
    return gaps


def mirror_current(root: Path, mirror: Path, password: bytes) -> bool:
    """An existing host mirror must hold every current mirrored ciphertext."""
    escrow = mirror.parent / "backup_passphrase.env"
    if escrow.is_file():
        shared = _backup_passphrase_value(escrow.read_bytes(), escrow=True)
        if not shared or _gpg_password(shared) != password:
            return False
    token, require_guardian = rotation_state(mirror.parent / _ROTATION_ESCROW)
    if not require_guardian and not mirror.exists():
        return True
    if not escrow.is_file() or not (mirror / _MIRROR_STAMP).is_file():
        return False
    current = {
        file.relative_to(root)
        for section in _MIRROR_SRC_SUBDIRS
        for file in (root / section).rglob("*.gpg")
        if file.is_file() and not _is_vault_archive(file.relative_to(root))
    }
    mirrored = {
        file.relative_to(mirror)
        for section in _MIRROR_SRC_SUBDIRS
        for file in (mirror / section).rglob("*.gpg")
        if file.is_file()
    }
    try:
        verified = (mirror.parent / _ROTATION_VERIFIED).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False
    return token is not None and verified == rotation_marker(token, password, "guardian") and current == mirrored and all(
        _same_ciphertext(root / name, mirror / name) for name in current
    )


def main() -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=(
        "verify", "previous", "mirror-current", "published", "mark-published", "reconcile-unchanged",
    ))
    parser.add_argument("stage", type=Path)
    parser.add_argument("root", type=Path, nargs="?")
    parser.add_argument("--inventory", type=Path)
    parser.add_argument("--receipts", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "reconcile-unchanged":
            if args.root is None:
                return 2
            with credential_mirror_lock(args.stage.parent):
                return 0 if reconcile_uncommitted_rotation(
                    args.stage, args.root, _gpg_password(sys.stdin.buffer.read()),
                ) else 1
        if args.command in {"published", "mark-published"}:
            return 0 if args.root is not None and published_rotation(
                args.stage, args.root, _gpg_password(sys.stdin.buffer.read()),
                publish=args.command == "mark-published",
            ) else 1
        if args.command == "mirror-current":
            password = _gpg_password(sys.stdin.buffer.read())
            return 0 if args.root is not None and mirror_current(args.root, args.stage, password) else 1
        if args.command == "previous":
            sys.stdout.buffer.write(read_backup_escrow(args.stage))
            return 0
        data = sys.stdin.buffer.read()
        if args.root is None:
            return 2
        current, _, previous = data.partition(b"\0")
        gaps = verify_generation(
            args.root, args.stage, _gpg_password(current), previous or None,
            inventory_file=args.inventory, receipts=args.receipts,
        )
        for name in gaps:
            print(f"Retained backup could not authenticate {name!r}", file=sys.stderr)
        print(len(gaps))
        return 0 if not gaps else 1
    except (OSError, ValueError):
        print("Retained backup ciphertext could not be verified.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
