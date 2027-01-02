#!/usr/bin/env python3
"""Reconcile the four reserved Genesis MCP namespaces in Antigravity user settings."""

import argparse
import ctypes
import fcntl
import fnmatch
import json
import os
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
from antigravity_json import settings_object  # noqa: E402
from codex_external_mcp import runtime_root  # noqa: E402

from genesis.mcp.tool_policy import SERVICES, read_policy  # noqa: E402

POLICY = ROOT / "config/mcp_tool_classification.toml"
RESERVED = {f"genesis-{name}" for name in SERVICES}


def _owned(rule):
    if not rule.startswith("mcp(") or not rule.endswith(")"):
        return False
    server, _, tool = rule[4:-1].partition("/")
    return server in RESERVED and bool(tool) and (tool.isidentifier() or all(
        c.isascii() and (c.isalnum() or c in "_.-") for c in tool
    ))


def _restricted(pair, rules):
    server = pair.split("/")[0]
    for rule in rules:
        rule = rule.strip()
        if rule == "mcp" or rule == "*":
            return True
        if not rule.casefold().startswith("mcp"):
            continue
        if not rule.startswith("mcp(") or not rule.endswith(")"):
            return True
        pattern = rule[4:-1].strip()
        if not pattern or any(c not in "-_./*?" and not c.isalnum() for c in pattern):
            return True
        if fnmatch.fnmatchcase(pair, pattern) or fnmatch.fnmatchcase(server, pattern):
            return True
    return False


def reconcile(settings, policy, excluded):
    permissions = settings.get("permissions", {})
    if not isinstance(permissions, dict):
        raise ValueError("permissions")
    for key in ("ask", "deny", "allow"):
        rules = permissions.get(key, [])
        if not isinstance(rules, list) or not all(isinstance(r, str) for r in rules):
            raise ValueError("permission rules")
    strict = permissions.get("ask", []) + permissions.get("deny", [])
    original = permissions.get("allow", [])
    keep = [rule for rule in original if not _owned(rule)]
    pairs = sorted(f"{server}/{tool}" for server, section in policy.items()
                   if server not in excluded for tool in section["preapproved"])
    updated = keep + [f"mcp({pair})" for pair in pairs if not _restricted(pair, strict)]
    if original == updated:
        return False
    settings.setdefault("permissions", {})["allow"] = updated
    return True


class Snapshot(NamedTuple):
    data: bytes
    device: int
    inode: int
    mode: int
    group: int
    changed: int


def _snapshot(path, *, writable=True):
    try:
        fd = os.open(path, os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("unsafe file")
        if info.st_mode & 0o7022 or (writable and (not info.st_mode & stat.S_IWUSR or os.listxattr(fd))):
            raise ValueError("unsupported permissions")
        return Snapshot(stream.read(), info.st_dev, info.st_ino, info.st_mode, info.st_gid, info.st_ctime_ns)


def _conflicts(path):
    try:
        if path.parent.is_symlink():
            raise ValueError("linked configuration directory")
        snapshot = _snapshot(path, writable=False)
        config = {} if snapshot is None else settings_object(snapshot.data)
        servers = config.get("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError("invalid server map")
        return RESERVED.intersection(name.casefold() for name in servers)
    except (OSError, ValueError, RecursionError):
        return RESERVED


def _sync(fd, data):
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(fd)


def _sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _backup(home, data):
    base = Path(os.environ.get("GENESIS_HOME") or home / ".genesis").expanduser()
    backups = base / "deploy-backups"
    created = [p for p in (backups, *backups.parents) if not p.exists()]
    backups.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="antigravity-", dir=backups))
    # A truncated copy must not pass for a backup: the data is written under a
    # temporary name and takes the real one only once it is synced.
    partial = directory / "settings.json.partial"
    try:
        _sync(os.open(partial, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), data)
        os.replace(partial, directory / "settings.json")
    except BaseException:
        # The temp's own unlink is what scripts/check_atomic_writes.py credits as
        # cleanup; the rmtree then removes the backup directory itself.
        partial.unlink(missing_ok=True)
        shutil.rmtree(directory, ignore_errors=True)
        raise
    # A directory's entry lives in its parent: the backup is reachable after a
    # crash only once its own directory (the rename), deploy-backups and every
    # directory this call made above it are synced (an existing parent may be
    # another writer's unsynced one).
    for parent in dict.fromkeys((directory, backups, backups.parent, *(p.parent for p in created))):
        _sync_directory(parent)


@contextmanager
def _directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError("unsafe directory")
        yield fd
    finally:
        os.close(fd)


def _publish(path, directory, original, data, verify):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".genesis-")
    tmp = Path(name)
    try:
        _sync(fd, data)
        if original is not None:
            os.chown(tmp, -1, original.group)
            tmp.chmod(stat.S_IMODE(original.mode))
        if (os.listxattr(tmp) or not verify() or _snapshot(path) != original
                or not os.path.samestat(os.fstat(directory), path.parent.lstat())):
            raise ValueError("settings or configuration changed")
        if original is None:
            # Linux RENAME_NOREPLACE also covers a concurrent first launch.
            rename = ctypes.CDLL(None, use_errno=True).renameat2
            if rename(directory, os.fsencode(tmp.name), directory, os.fsencode(path.name), 1):
                raise OSError(ctypes.get_errno(), "cannot create settings")
        else:
            os.replace(tmp.name, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        # The temp's own name in the verified directory, as the rename used it.
        with suppress(FileNotFoundError):
            os.unlink(tmp.name, dir_fd=directory)


def setup(home, *, check=False, dry_run=False, remove=False, policy_path=POLICY):
    gemini = home / ".gemini"
    path = gemini / "antigravity-cli/settings.json"
    global_path = gemini / "config/mcp_config.json"
    if gemini.is_symlink() or path.parent.is_symlink():
        raise ValueError("linked directory")
    with _directory(home) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        original = _snapshot(path)
        settings = {} if original is None else settings_object(original.data)
        excluded = set() if remove else _conflicts(global_path)
        policy = {} if remove else read_policy(policy_path)
        if excluded:
            print("Antigravity global MCP configuration conflicts or is unreadable. "
                  "Withholding rules for " + ", ".join(sorted(excluded)), file=sys.stderr)
        if not reconcile(settings, policy, excluded):
            print("Antigravity permissions unchanged.")
            return int(bool(excluded))
        if dry_run or check:
            print("Antigravity permissions would change.")
            return int(check or bool(excluded))

        def verify():
            return remove or (excluded == _conflicts(global_path) and policy == read_policy(policy_path))

        data = (json.dumps(settings, indent=2, allow_nan=False) + "\n").encode()
        if original is not None:
            _backup(home, original.data)
        gemini.mkdir(exist_ok=True, mode=0o700)
        path.parent.mkdir(exist_ok=True, mode=0o700)
        with _directory(path.parent) as directory:
            _publish(path, directory, original, data, verify)
        print("Antigravity permissions updated.")
        return int(bool(excluded))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="exit 1 for drift or conflicts")
    mode.add_argument("--dry-run", action="store_true", help="report changes without writing")
    parser.add_argument("--remove", action="store_true", help="remove only exact Genesis grants")
    args = parser.parse_args()
    try:
        policy = POLICY if args.remove else runtime_root(ROOT) / POLICY.relative_to(ROOT)
    except SystemExit:
        print("Antigravity setup could not locate the primary checkout.", file=sys.stderr)
        return 2
    try:
        return setup(Path.home(), policy_path=policy, **vars(args))
    except (OSError, ValueError, RecursionError, RuntimeError, AttributeError):
        print("Antigravity setup incomplete. Check file safety, JSON and concurrent changes.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
