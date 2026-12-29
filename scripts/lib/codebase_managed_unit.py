"""Stateless typed systemd contract reader for the managed query unit."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import stat
import subprocess
from contextlib import suppress
from pathlib import Path

from code_intel_cbm_admission import _mount_path, number, resolve_cgroup
from code_intel_cbm_worker import qualified_release
from managed_units import stamp


def read_document(path: Path, *, open_flags: int, capture=None) -> dict:
    fd = os.open(path, os.O_RDONLY | open_flags)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("managed settings must be regular")
        payload = stream.read(65537)
    if len(payload) > 65536:
        raise ValueError("managed settings exceed 64 KiB")
    try:
        value = json.loads(payload)
    except RecursionError as error:
        raise ValueError("managed JSON nesting exceeds parser limit") from error
    if not isinstance(value, dict):
        raise ValueError("managed settings must be an object")
    if capture is not None:
        capture(payload)
    return value


def systemctl_env() -> dict[str, str]:
    """The user-manager environment from src/genesis/util/systemd.py.

    Loaded by path because this script runs isolated (-I). Without it a service
    started with no XDG_RUNTIME_DIR / DBUS_SESSION_BUS_ADDRESS cannot reach the
    user manager, and every systemctl --user call fails.
    """
    captured = globals().get("_CAPTURED_SYSTEMCTL_ENV")
    if captured is not None:
        return captured()
    spec = importlib.util.spec_from_file_location(
        "_genesis_util_systemd",
        Path(__file__).resolve().parents[2] / "src/genesis/util/systemd.py",
    )
    if spec is None or spec.loader is None:
        raise ImportError("could not load systemd utilities")
    systemd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(systemd)
    return systemd.systemctl_env()


RUNNER_UNIT = "genesis-code-intel.service"


def _environment_list(value, what: str) -> dict[str, str]:
    if (not isinstance(value, list)
            or not all(isinstance(item, str) and "=" in item for item in value)):
        raise ValueError(f"invalid {what} environment")
    return dict(item.split("=", 1) for item in value)  # later entries win, as in systemd


class RunnerEnvironmentUnsupported(ValueError):
    """The runner unit sets values the bus cannot show; its message is fixed and path-free."""


def runner_environment() -> dict[str, str]:
    """The runner environment alone, for consumers that select no slice."""
    return _runner_service()[0]


def runner_configuration() -> tuple[dict[str, str], str]:
    """The runner environment and Slice= from one Service read (#5497).

    A policy decision takes its switches and its inherited slice from the
    same read, so a daemon-reload between reads cannot mix generations.
    """
    environment, service = _runner_service()
    result = typed_property(service, "Slice", "s")
    if result == "-.slice" or re.fullmatch(r"[A-Za-z0-9_.\\-]+\.slice", result) is None:
        raise ValueError("runner slice unavailable")
    return environment, result


def _runner_service() -> tuple[dict[str, str], dict]:
    """What the user manager gives the installed runner unit, whoever asks (#5497).

    The manager environment overlaid by the unit's merged Environment= (unit
    file plus drop-ins), then UnsetEnvironment= applied last, as systemd does
    (a name removes the variable, NAME=value only that exact assignment).
    EnvironmentFile= and PassEnvironment= contents are not visible on the bus,
    so a runner unit declaring either refuses rather than fingerprinting without
    them; the shipped runner unit declares neither.
    """
    try:
        loaded = typed_property(loaded_properties(RUNNER_UNIT, "Unit"), "LoadState", "s")
        manager = bus_call("/org/freedesktop/systemd1", "org.freedesktop.DBus.Properties", "Get", "ss",
                           "org.freedesktop.systemd1.Manager", "Environment")
        service = loaded_properties(RUNNER_UNIT, "Service")
        unit, unset = service.get("Environment"), service.get("UnsetEnvironment")
        files, passed = service.get("EnvironmentFiles"), service.get("PassEnvironment")
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("code-intel runner unit environment is unreadable") from error
    if loaded != "loaded":
        raise ValueError("code-intel runner unit is not loaded")
    if (not isinstance(files, dict) or files.get("type") != "a(sb)" or not isinstance(files.get("data"), list)
            or not isinstance(passed, dict) or passed.get("type") != "as"
            or not isinstance(passed.get("data"), list)):
        raise ValueError("invalid runner unit environment sources")
    if files["data"] or passed["data"]:
        raise RunnerEnvironmentUnsupported(
            "runner unit EnvironmentFile= or PassEnvironment= is not supported: "
            "its values are not visible on the bus; use Environment=")
    data = manager["data"]
    if (manager["type"] != "v" or not isinstance(data, list) or len(data) != 1
            or not isinstance(data[0], dict) or data[0].get("type") != "as"):
        raise ValueError("invalid manager environment")
    environment = _environment_list(data[0].get("data"), "manager")
    if not isinstance(unit, dict) or unit.get("type") != "as":
        raise ValueError("invalid runner unit environment")
    environment.update(_environment_list(unit.get("data"), "runner unit"))
    if (not isinstance(unset, dict) or unset.get("type") != "as" or not isinstance(unset.get("data"), list)
            or not all(isinstance(item, str) and item for item in unset["data"])):
        raise ValueError("invalid runner unit UnsetEnvironment")
    for item in unset["data"]:
        name, assigned, value = item.partition("=")
        if not assigned or environment.get(name) == value:
            environment.pop(name, None)
    if not environment.get("PATH"):
        raise ValueError("runner unit environment has no PATH")
    return environment, service


def bus_call(path: str, interface: str, method: str, *args: str, timeout: float = 30) -> dict:
    result = subprocess.run(
        ["/usr/bin/busctl", "--user", "--json=short", "call", "org.freedesktop.systemd1",
         path, interface, method, *args],
        capture_output=True, text=True, check=True, timeout=timeout, env=systemctl_env(),
    )
    value = json.loads(result.stdout)
    if not isinstance(value, dict) or set(value) != {"type", "data"}:
        raise ValueError("invalid typed manager response")
    return value


def loaded_properties(unit: str, interface: str) -> dict:
    value = bus_call("/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
                     "LoadUnit", "s", unit)
    data = value["data"]
    if (value["type"] != "o" or not isinstance(data, list) or len(data) != 1
            or not isinstance(data[0], str)
            or not re.fullmatch(r"/org/freedesktop/systemd1/unit/[A-Za-z0-9_]+", data[0])):
        raise ValueError("invalid loaded unit object path")
    value = bus_call(data[0], "org.freedesktop.DBus.Properties", "GetAll", "s",
                     "org.freedesktop.systemd1." + interface)
    if (value["type"] != "a{sv}" or not isinstance(value["data"], list)
            or len(value["data"]) != 1 or not isinstance(value["data"][0], dict)):
        raise ValueError("invalid loaded unit properties")
    return value["data"][0]


def typed_property(properties: dict, name: str, signature: str):
    value = properties.get(name)
    if (not isinstance(value, dict) or set(value) != {"type", "data"}
            or value["type"] != signature):
        raise ValueError(f"invalid loaded {name}")
    result = value["data"]
    if signature == "s" and not isinstance(result, str):
        raise ValueError(f"invalid loaded {name}")
    if signature in ("t", "i"):
        low, high = (0, 2**64 - 1) if signature == "t" else (-2**31, 2**31 - 1)
        if type(result) is not int or not low <= result <= high:
            raise ValueError(f"invalid loaded {name}")
    return result


def validate_backend(config: dict, backend: str, validate_absolute, parameters=None) -> None:
    unit = loaded_properties(backend, "Unit")
    if (typed_property(unit, "LoadState", "s") != "loaded"
            or typed_property(unit, "Id", "s") != backend):
        raise ValueError("managed backend is not the loaded installed unit")
    properties = loaded_properties(backend, "Service")
    expected = {"Type": ("s", "exec"), "WorkingDirectory": ("s", "/"),
                "MemoryMax": ("t", 2 * 1024**3), "MemorySwapMax": ("t", 0),
                "OOMScoreAdjust": ("i", 500), "KillMode": ("s", "control-group"),
                "Restart": ("s", "no")}
    for name, (signature, required) in expected.items():
        if typed_property(properties, name, signature) != required:
            raise ValueError(f"loaded managed backend has incompatible {name}")
    for name, low, high in (("TasksMax", 0, 128), ("CPUQuotaPerSecUSec", 1, 2000000),
                            ("TimeoutStartUSec", 1, 120000000),
                            ("TimeoutStopUSec", 1, 30000000)):
        if not low <= typed_property(properties, name, "t") <= high:
            raise ValueError(f"loaded managed backend has incompatible {name}")
    # VENV_PATH is the installer's explicit selection. Keep its literal spelling:
    # resolving bin/python would discard the environment's identity.
    main, home, venv = parameters or (
        config["main"], str(Path.home()),
        os.environ.get("VENV_PATH") or config["main"] + "/.venv",
    )
    validate_absolute(venv)
    argv = ["/bin/sh", "-c", 'exec "$@"', "--", venv + "/bin/python", "-I",
            main + "/scripts/codebase_managed.py", "--config",
            home + "/.genesis/config/codebase-managed.json"]
    for name, role in (("ExecStartEx", "serve"), ("ExecStartPostEx", "ready"),
                       ("ExecConditionEx", None), ("ExecStartPreEx", None),
                       ("ExecReloadEx", None), ("ExecStopEx", None), ("ExecStopPostEx", None)):
        commands = typed_property(properties, name, "a(sasasttttuii)")
        if not isinstance(commands, list) or len(commands) != (1 if role else 0):
            raise ValueError(f"loaded managed backend has incompatible {name}")
        if role:
            record = commands[0]
            if (not isinstance(record, list) or len(record) != 10
                    or record[:3] != ["/bin/sh", argv + [role], ["no-env-expand"]]
                    or any(type(item) is not int for item in record[3:])
                    or any(not 0 <= item < 2**64 for item in record[3:7])
                    or not 0 <= record[7] < 2**32
                    or any(not -2**31 <= item < 2**31 for item in record[8:])):
                raise ValueError(f"loaded managed backend has incompatible {name}")


def manager_unit_paths() -> tuple[Path, ...]:
    value = bus_call("/org/freedesktop/systemd1", "org.freedesktop.DBus.Properties",
                     "Get", "ss", "org.freedesktop.systemd1.Manager", "UnitPath")
    if value["type"] != "v" or not isinstance(value["data"], list) or len(value["data"]) != 1:
        raise ValueError("invalid native UnitPath response")
    paths = typed_property({"UnitPath": value["data"][0]}, "UnitPath", "as")
    if not isinstance(paths, list) or not paths:
        raise ValueError("missing native UnitPath")
    return tuple(unit_path(path) for path in paths)


def unit_path(value: str) -> Path:
    if (not isinstance(value, str) or not value or any(c in value for c in "\n\r\x00")
            or not Path(value).is_absolute() or ".." in Path(value).parts):
        raise ValueError("unsupported canonical unit path")
    return Path(value)


def retirement_parameters(backend: str) -> tuple[str, str, str]:
    """Read inert parameters, never settings or the current virtualenv selection."""
    properties = loaded_properties(backend, "Service")
    parameters = []
    for field, role in (("ExecStartEx", "serve"), ("ExecStartPostEx", "ready")):
        records = typed_property(properties, field, "a(sasasttttuii)")
        if not isinstance(records, list) or len(records) != 1:
            raise ValueError("unsupported retirement command shape")
        record = records[0]
        if (not isinstance(record, list) or len(record) != 10 or record[0] != "/bin/sh"
                or record[2] != ["no-env-expand"] or not isinstance(record[1], list)
                or len(record[1]) != 10 or not all(isinstance(x, str) for x in record[1])):
            raise ValueError("unsupported retirement command shape")
        argv = record[1]
        if (argv[:4] != ["/bin/sh", "-c", 'exec "$@"', "--"]
                or argv[5] != "-I" or argv[7] != "--config" or argv[9] != role):
            raise ValueError("unsupported retirement command shape")
        parts = []
        for value, suffix in ((argv[6], "/scripts/codebase_managed.py"),
                              (argv[8], "/.genesis/config/codebase-managed.json"),
                              (argv[4], "/bin/python")):
            if not value.endswith(suffix):
                raise ValueError("unsupported retirement command path")
            prefix = value[:-len(suffix)]
            unit_path(prefix)
            parts.append(prefix)
        parameters.append(tuple(parts))
    if parameters[0] != parameters[1]:
        raise ValueError("retirement command parameters disagree")
    return parameters[0]


def canonical_bytes(template: Path, parameters: tuple[str, str, str] | None) -> bytes:
    body = template.read_text()
    tokens = {}
    if parameters:
        for token, value in zip(("REPO", "HOME", "VENV"), parameters, strict=True):
            unit_path(value)
            escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
            tokens["__" + token + "_EXEC__"] = escaped
    placeholders = re.findall(r"__[A-Z_]+__", body)
    if any(token not in tokens for token in placeholders):
        raise ValueError("unresolved canonical unit template")
    return re.sub(r"__[A-Z_]+__", lambda match: tokens[match[0]], body).encode()


def source_snapshot(paths: tuple[Path, ...], unit: str, roots: tuple[Path, Path]):
    """Reject competing sources/override namespaces without resolving precedence."""
    stem, suffix = unit.rsplit(".", 1)
    scopes = [unit, suffix]
    scopes.extend(stem[:i + 1] + "." + suffix
                  for i, char in enumerate(stem) if char == "-")
    scopes = [scope + kind for scope in scopes
              for kind in (".d", ".wants", ".requires", ".upholds")]
    selected, seen = [], set()
    for root in paths:
        physical = artifact_parent(root)
        if physical in seen:
            continue  # selected directory aliases share one physical namespace
        seen.add(physical)
        for scope in scopes:
            try:
                (root / scope).lstat()
            except FileNotFoundError:
                continue
            raise ValueError(f"unsupported managed unit override namespace: {root / scope}")
        path = root / unit
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or physical not in {r.resolve() for r in roots}:
            raise ValueError(f"unsupported managed unit source: {path}")
        selected.append(path)
    if not selected:
        return None
    if len(selected) != 1:
        raise ValueError(f"competing managed unit sources: {unit}")
    path = selected[0]
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("managed unit source is not regular")
        body = stream.read(65537)
    if len(body) > 65536:
        raise ValueError("managed unit source is too large")
    return path.resolve(), (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size), body


def canonical_sources(script: Path, roots: tuple[Path, Path], names: tuple[str, str], config=None):
    paths = manager_unit_paths()
    # Supported native default layout, not a resolver for arbitrary manager XDG
    # or SYSTEMD_UNIT_PATH selections. The literal sibling survives root aliases.
    controls = tuple(Path(str(root) + ".control").resolve() for root in roots)
    if tuple(path.resolve() for path in paths[:2]) != controls:
        raise ValueError("unsupported native managed unit namespace")
    if not all(root.resolve() in {p.resolve() for p in paths} for root in roots):
        raise ValueError("native managed unit namespace is missing")
    snapshots, errors = {}, []
    for index, unit in enumerate(names):
        try:
            snapshot = source_snapshot(paths, unit, roots)
            parameters = None
            if snapshot:
                if index == 0:
                    parameters = ((config["main"], str(Path.home()),
                                   os.environ.get("VENV_PATH") or config["main"] + "/.venv")
                                  if config else retirement_parameters(unit))
                template = script.parent / "systemd" / (unit + ".template")
                expected = canonical_bytes(template, parameters)
                if snapshot[2] not in (expected, stamp(expected)):
                    raise ValueError(f"unsupported noncanonical managed unit: {unit}")
            snapshots[unit] = (snapshot, parameters)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            errors.append(f"{unit}: {error}")
    if errors:
        raise ValueError("canonical unit authority refused: " + "; ".join(errors))
    return paths, snapshots


def validate_source_identity(unit: str, snapshot) -> None:
    properties = loaded_properties(unit, "Unit")
    if (typed_property(properties, "Id", "s") != unit
            or typed_property(properties, "Names", "as") != [unit]
            or typed_property(properties, "LoadState", "s") != "loaded"
            or typed_property(properties, "SourcePath", "s") != ""
            or typed_property(properties, "DropInPaths", "as") != []
            or unit_path(typed_property(properties, "FragmentPath", "s")).resolve() != snapshot[0]):
        raise ValueError(f"unsupported refreshed managed unit identity: {unit}")


def implicit_slice_absent(unit: str) -> bool:
    """Native slices need no fragment; loaded alone is not provider presence."""
    properties = loaded_properties(unit, "Unit")
    expected = {"Id": ("s", unit), "Names": ("as", [unit]), "LoadState": ("s", "loaded"),
                "FragmentPath": ("s", ""), "SourcePath": ("s", ""),
                "DropInPaths": ("as", []), "UnitFileState": ("s", "")}
    return (all(typed_property(properties, name, signature) == value
                for name, (signature, value) in expected.items())
            and typed_property(properties, "Transient", "b") is False)


def native_install(action: str, unit: str, *, runtime: bool = False) -> None:
    """Use the inspected manager's reader; no client-side fallback or reload."""
    if action not in ("enable", "disable"):
        raise ValueError("unsupported native install operation")
    method = "EnableUnitFiles" if action == "enable" else "DisableUnitFiles"
    args = ("asbb", "1", unit, str(runtime).lower(), "false") if action == "enable" else (
        "asb", "1", unit, str(runtime).lower())
    value = bus_call("/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager", method, *args)
    expected = "ba(sss)" if action == "enable" else "a(sss)"
    data = value["data"]
    if (value["type"] != expected or not isinstance(data, list)
            or len(data) != (2 if action == "enable" else 1)
            or (action == "enable" and data[0] is not True)):
        raise ValueError("invalid native installation response")
    changes = data[-1]
    if (not isinstance(changes, list) or any(not isinstance(row, list) or len(row) != 3
            or not all(isinstance(item, str) for item in row) for row in changes)):
        raise ValueError("invalid native installation changes")


def artifact_parent(path: Path) -> Path:
    # Directory aliases are selected native namespaces. Resolve parents only;
    # final artifact links must never resolve into their target files.
    for ancestor in (path, *path.parents):
        if ancestor.is_symlink():
            ancestor.resolve(strict=True)  # a dangling directory alias is not absence
    if path.is_symlink() or path.exists():
        parent = path.resolve(strict=True)
        if not parent.is_dir():
            raise ValueError(f"refusing non-directory managed unit parent: {path}")
        return parent
    return path.resolve()  # definitely absent ordinary directory: no creation


def artifact_snapshot(path: Path):
    try:
        value = path.lstat()
    except FileNotFoundError:
        return None
    if not (stat.S_ISREG(value.st_mode) or stat.S_ISLNK(value.st_mode)):
        raise ValueError(f"refusing non-file managed unit artifact: {path}")
    return value.st_dev, value.st_ino, stat.S_IFMT(value.st_mode)


def parent_identity(path: Path):
    try:
        value = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(value.st_mode):
        raise ValueError(f"refusing non-directory managed unit parent: {path}")
    return value.st_dev, value.st_ino


def _writable_path(path: Path, *, directory: bool, readable: bool = False) -> None:
    """Observe this caller's namespace without creating a probe or directory."""
    target = path
    while True:
        try:
            info = target.stat()
            break
        except FileNotFoundError:
            if target.is_symlink() or target == target.parent:
                raise
            target = target.parent
    if (directory or target != path) and not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"managed worker requires a directory: {path}")
    if target == path and not directory and not stat.S_ISREG(info.st_mode):
        raise ValueError(f"managed worker requires a regular file: {path}")
    permission = os.W_OK | (os.X_OK if stat.S_ISDIR(info.st_mode) else 0)
    if readable and target == path:
        permission |= os.R_OK
    if (os.statvfs(target).f_flag & os.ST_RDONLY
            or not os.access(target, permission, effective_ids=True)):
        raise ValueError(
            f"managed worker write path unavailable: {path}; check permissions and the "
            "runner's operator-owned ReadWritePaths allowlist"
        )


def queue_initialization_advisory() -> dict:
    """Conditional append-lock prerequisites; no schema or contention probe."""
    result = {
        "path": None, "exists": None, "state": "unavailable", "error": None,
        "required_when": "queue initialization or schema upgrade",
    }
    try:
        state = absolute(os.environ.get("GENESIS_HOME") or str(Path.home() / ".genesis"))
        lock = state / "index-requests/.queue-db-init.lock"
        result["path"] = str(lock)
        try:
            lock.lstat()
            result["exists"] = True
        except FileNotFoundError:
            result["exists"] = False
        _writable_path(lock, directory=False)
        result["state"] = "observed_writable" if result["exists"] else "absent"
    except (OSError, ValueError, RuntimeError) as error:
        result["error"] = str(error)
    return result


def verify_worker_writes(config: dict, persistence: bool) -> None:
    """Advisory write prerequisites; real IO failures retain their classification."""
    state = absolute(os.environ.get("GENESIS_HOME") or str(Path.home() / ".genesis"))
    cache = Path(config["cache"])
    queue = state / "index-requests"
    for path in (Path(config["runtime"]), state / "locks"):
        _writable_path(path, directory=True)
    for path in (cache, queue):
        _writable_path(path, directory=True, readable=True)
    _writable_path(state / "code-intelligence-runner.log", directory=False)
    for database in (queue / "queue.sqlite3", *cache.glob("*.db")):
        if database.name == "_config.db":
            continue  # immutable configuration is validated through the RO reader
        for suffix in ("", "-wal", "-shm", "-journal"):
            _writable_path(Path(str(database) + suffix), directory=False, readable=True)
    if persistence:
        _writable_path(Path("/tmp"), directory=True)  # noqa: S108 - observe pinned root; no creation
        _writable_path(Path(config["main"]) / ".codebase-memory", directory=True)


def absolute(raw: str) -> Path:
    if not isinstance(raw, str) or not raw or any(c in raw for c in "\n\r\x00"):
        raise ValueError("invalid managed path")
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError("managed path must be absolute")
    return path


def units_dir() -> Path:
    return Path.home() / ".config/systemd/user"


def first_existing_parent(path: Path) -> Path:
    parent = path.parent
    while not parent.exists():
        parent = parent.parent
    return parent


def config_path(raw: str) -> Path:
    path = absolute(raw)
    if not path.name:
        raise ValueError("settings path must name a file")
    return absolute(str(path.parent.resolve() / path.name))


def resolve_control_group(control: str) -> tuple[Path, Path, int]:
    """Map an existing manager ControlGroup through the visible v2 namespace."""
    path = absolute(control)
    if ".." in path.parts:
        raise ValueError("invalid managed ControlGroup")
    mountinfo = Path("/proc/self/mountinfo")
    _, root, version = resolve_cgroup(Path("/proc/self/cgroup"), mountinfo)
    if version != 2:
        raise ValueError("managed observation requires visible cgroup v2 state")
    mappings = []
    for row in mountinfo.read_text().splitlines():
        left, separator, right = row.partition(" - ")
        fields = left.split()
        if (
            separator
            and right.split()[:1] == ["cgroup2"]
            and len(fields) >= 5
            and _mount_path(fields[4]) == root
        ):
            mappings.append(_mount_path(fields[3]))
    if len(set(mappings)) != 1:
        raise ValueError("ambiguous managed cgroup mount")
    mounted = mappings[0]
    relative = path.relative_to(mounted) if path.is_relative_to(mounted) else path.relative_to("/")
    group = root / relative
    return group, root, version


def cgroup_empty(control: str) -> None:
    if not control:
        return
    group, _, _ = resolve_control_group(control)
    try:
        values = dict(line.split() for line in (group / "cgroup.events").read_text().splitlines())
    except FileNotFoundError:
        if group.exists():
            raise
        return  # stopped group has been removed from the visible hierarchy
    if values.get("populated") != "0":
        raise ValueError("managed cgroup still contains processes (including descendants)")


def index_writer_targets_main(argv: list[str], cwd: Path, main: Path) -> bool:
    """Recognize repository targets of the existing wrapper and native modes."""
    entrypoint = main / "scripts/lib/code_intel_index.sh"
    for index, arg in enumerate(argv[:-1]):
        if Path(arg).name != "code_intel_index.sh":
            continue
        candidate = Path(arg) if Path(arg).is_absolute() else cwd / arg
        if candidate.resolve() == entrypoint and (cwd / argv[index + 1]).resolve() == main:
            return True
    # GITNEXUS_BIN permits arbitrary executable names. Exact analyze arguments
    # targeting main are possible writers, including after the wrapper exits.
    # Skip argv[0]; an executable itself can be named analyze.
    for index, arg in enumerate(argv[1:], 1):
        if arg != "analyze":
            continue
        tail = argv[index + 1 :]
        target = cwd / tail[0] if tail and not tail[0].startswith("-") else cwd
        if target.resolve() == main:
            return True
    return False


def sentinel_armed(raw: str) -> bool:
    try:
        os.lstat(raw)
    except FileNotFoundError:
        return any(os.path.lexists(p) and not os.path.exists(p) for p in Path(raw).parents)
    except OSError:
        return True
    return True


def validate_provider_paths(config: dict) -> None:
    """The pinned POSIX provider folds backslashes before native storage use."""
    for key in ("main", "cache"):
        path = absolute(config[key])
        physical = path.resolve()
        # Python 3.13+ non-strict resolve leaves symlink loops unresolved.
        # Let the kernel reject loops in both the literal and resolved paths;
        # missing staging directories remain supported.
        for candidate in (path, physical):
            with suppress(FileNotFoundError):
                candidate.stat()
        if "\\" in str(path) or "\\" in str(physical):
            raise ValueError(f"pinned provider does not support backslash in {key} paths")


def native_env(config: dict, *, environment=None) -> dict[str, str]:
    validate_provider_paths(config)
    selected = os.environ if environment is None else environment
    env = {k: v for k, v in selected.items() if not k.startswith("CBM_")}
    env.update(
        CBM_CACHE_DIR=config["cache"],
        CBM_RUNTIME_DIR=config["runtime"],
        CBM_ALLOWED_ROOT=config["main"],
    )
    return env


def verify_memory_ancestors(leaf: Path, root: Path) -> None:
    """Every visible finite ancestor must admit the full query aggregate."""
    cursor = leaf.parent
    while cursor == root or root in cursor.parents:
        try:
            limit = (cursor / "memory.max").read_text().strip()
        except FileNotFoundError:
            if cursor != root:
                raise
            limit = "max"  # true cgroup filesystem root has no memory.max
        if limit != "max" and number(limit, "ancestor memory.max") < 2 * 1024**3:
            raise ValueError("ancestor cap is smaller than managed query budget")
        if cursor == root:
            break
        cursor = cursor.parent


def validate_frontend_boundary(unit: str, leaf: Path, root: Path, version: int, slice_name: str) -> None:
    if not re.fullmatch(r"genesis-cbm-query-client-[0-9a-f]{32}\.service", unit):
        raise ValueError("invalid managed frontend unit")
    if version != 2 or leaf == root or leaf.name != unit or leaf.parent.name != slice_name:
        raise ValueError("managed frontend is outside its capped client slice")
    for node, memory, tasks in ((leaf, 256 * 1024**2, 32), (leaf.parent, 2 * 1024**3, 512)):
        if (
            (node / "memory.max").read_text().strip() != str(memory)
            or (node / "memory.swap.max").read_text().strip() != "0"
            or (node / "pids.max").read_text().strip() != str(tasks)
        ):
            raise ValueError("managed frontend lacks exact memory/swap/task caps")
    verify_memory_ancestors(leaf, root)


def frontend_command(main: Path, settings: Path, unit: str, backend: str, slice_name: str) -> list[str]:
    """Build the native frontend transport from validated literal parameters."""
    venv = os.environ.get("VENV_PATH") or str(main) + "/.venv"
    absolute(venv)
    interpreter = venv + "/bin/python"
    if not Path(interpreter).is_file() or not os.access(interpreter, os.X_OK):
        raise ValueError("selected installed interpreter is unavailable")
    helper = str(main / "scripts/codebase_managed.py")
    command = ["/usr/bin/systemd-run", "--user", "--pipe", "--quiet", "--collect", "--wait",
               "--unit=" + unit, "--slice=" + slice_name, "--working-directory=/",
               "--setenv=HOME=" + os.environ["HOME"], "--setenv=VENV_PATH=" + venv]
    for key, value in (("PYTHON", interpreter), ("HELPER", helper),
                       ("CONFIG", str(settings)), ("UNIT", unit)):
        if key != "UNIT":
            absolute(value)
        command.append("--setenv=CBM_CLIENT_" + key + "=" + value)
    for value in ("Requisite=" + backend, "After=" + backend, "StopPropagatedFrom=" + backend,
                  "KillMode=control-group", "MemoryMax=256M", "MemorySwapMax=0",
                  "TasksMax=32", "OOMScoreAdjust=500"):
        command.extend(("-p", value))
    bridge = 'exec "$$CBM_CLIENT_PYTHON" -I "$$CBM_CLIENT_HELPER" --config "$$CBM_CLIENT_CONFIG" client --unit "$$CBM_CLIENT_UNIT"'
    command.extend(("--", "/bin/sh", "-c", bridge))
    return command


def verify_binary_access(fd: int, *, execute: bool) -> None:
    """Retain source mode checks; executing roles also need effective inode access."""
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111
            or (execute and not os.access(f"/proc/self/fd/{fd}", os.X_OK, effective_ids=True))):
        raise ValueError("managed binary must be a regular executable")


def open_qualified_binary(path: Path, expected_build: str | None = None, *, execute: bool = True):
    """Retain a verified inode; only nonexecuting staging may discover its build."""
    if execute and expected_build is None:
        raise ValueError("executing roles require the configured expected build")
    if expected_build is not None:
        qualified_release(expected_build)
    absolute(str(path))
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    try:
        verify_binary_access(fd, execute=execute)
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        build = digest.hexdigest()
        try:
            qualified_release(build)
        except ValueError as error:
            raise ValueError("unsupported managed executable; repeat acceptance before upgrading") from error
        if expected_build is not None and build != expected_build:
            raise ValueError("managed executable differs from the configured build")
        stream.seek(0)
        return stream, build
    except BaseException:
        stream.close()
        raise


def parse_arguments(argv: list[str] | None, description: str | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--config", default=None)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("configure")
    for key in ("main", "binary", "state", "sentinel"):
        setup.add_argument("--" + key, required=True)
    commands.add_parser("status")
    commands.add_parser("serve")
    commands.add_parser("ready")
    commands.add_parser("launch")
    child = commands.add_parser("client")
    child.add_argument("--unit", required=True)
    availability = commands.add_parser("available")
    availability.add_argument("--repo", required=True)
    availability.add_argument("--persistence", choices=("true", "false"), default="true")
    for command in ("enable", "disable", "remove"):
        commands.add_parser(command)
    teardown = commands.add_parser("uninstall")
    teardown.add_argument("arguments", nargs=argparse.REMAINDER)
    verification = commands.add_parser("verify-uninstall-locks")
    verification.add_argument("fds", type=int, nargs=3)
    return parser.parse_args(argv)
