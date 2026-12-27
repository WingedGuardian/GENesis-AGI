"""Pinned stock CBM worker adapter, called only inside the admitted batch scope.

Ordinary v0.11 CLI calls delegate to the account daemon, so their worker inherits
that daemon's limits. This managed adapter runs stock internal worker mode in the
queue's existing scope, preserving native cohort, mutation locks and publication.
No provider patch or separate IPC namespace is used. Internal ABI is exact-build
pinned. Crashes fail the queued attempt; provider skip-and-retry is not reproduced.
The entrypoint's cgroup watchdog owns cancellation and descendant cleanup.
"""

from __future__ import annotations

import argparse
import json
import os
import runpy
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from types import MappingProxyType

# v0.11.0 Linux x86_64 portable release, independently matched to release digest.
BUILD = "ce11c141431aeadd788506c3a7e6942db8fd438dec369d0707a39ec9fd8c6510"  # pragma: allowlist secret (public executable digest, not a secret)
# v0.12.1 Linux amd64 portable release, natively qualified (#4604). Its discovery
# limits are about four times the measured eligible corpus.
BUILD_0_12_1 = "77745491f0a9c346d6da23eed4d92b5feaa31a27a883c9faa4fa9f47c8183705"  # pragma: allowlist secret (public executable digest, not a secret)
RELEASES = MappingProxyType({
    BUILD: MappingProxyType(dict(version="0.11.0", worker="v0.11.0-stock-worker", index_policy=None)),
    BUILD_0_12_1: MappingProxyType(dict(
        version="0.12.1", worker="v0.12.1-stock-worker",
        index_policy=MappingProxyType({"index_max_files": "21200", "index_max_source_mb": "300"}))),
})
DISCOVERY_LIMITS = MappingProxyType({
    "index_max_files": (1, 10_000_000),
    "index_max_source_mb": (1, 1_048_576),
})
# The v0.13 worker requires exactly four strings, even when a limit is off.
# This defines its wire format only. Admission still requires a reviewed digest.
WORKER_LIMITS_0_13_0 = MappingProxyType({
    **DISCOVERY_LIMITS,
    "index_max_rss_mb": (64, 1_048_576),
    "index_max_duration_seconds": (1, 86_400),
})
MAX_RESPONSE = 1024 * 1024
JOB_CAP = 8 * 1024**3


def qualified_release(build: str):
    """Select reviewed code policy by exact digest, never by a version range."""
    if not isinstance(build, str) or build not in RELEASES:
        raise ValueError("unsupported managed build; repeat acceptance before upgrading")
    return RELEASES[build]


def worker_request(config: dict, args: argparse.Namespace) -> str:
    release = qualified_release(config["build"])
    if "index_policy" not in release:
        raise ValueError("qualified record lacks a worker index policy declaration")
    policy = release["index_policy"]
    request = {"repo_path": config["main"], "mode": args.mode, "persistence": args.persistence == "true"}
    four_keys = release["version"] == "0.13.0"
    if four_keys or policy is not None:
        limits = WORKER_LIMITS_0_13_0 if four_keys else DISCOVERY_LIMITS
        if not isinstance(policy, MappingProxyType) or policy.keys() != limits.keys():
            raise ValueError("worker index policy requires the exact resource keys for this release")
        for key, (minimum, maximum) in limits.items():
            value = policy[key]
            if type(value) is not str or (value != "off" and not (
                len(value) <= len(str(maximum)) and value.isascii() and value.isdecimal()
                and minimum <= int(value) <= maximum
            )):
                raise ValueError(f"worker index policy has an invalid {key}")
        request["_cbm_index_policy"] = dict(policy)
    return json.dumps(request)


def verify_scope(env: dict[str, str], *, headroom: bool = True) -> int:
    """Reuse destination-scope admission; never accept a caller-only cap.

    The queued path checks scope identity before registration and capacity
    (``headroom``) after it, so a capacity refusal defers instead of holding.
    """
    admission = globals().get("_CAPTURED_ADMISSION")
    if admission is None:
        admission = runpy.run_path(str(Path(__file__).with_name("code_intel_cbm_admission.py")))
    number = admission["number"]
    try:
        cap = number(env.get("CODE_INTEL_CHILD_CAP_BYTES", ""), "worker cap")
        admission["assess"](
            cap,
            number(env.get("CODE_INTEL_CHILD_RESERVE_BYTES", ""), "sibling reserve"),
            env.get("CODE_INTEL_CHILD_SCOPE_UNIT", ""),
            cache_reserve=number(
                env.get("CODE_INTEL_FILE_CACHE_RESERVE_BYTES", "2147483648"), "cache reserve"
            ),
            headroom=headroom,
        )
        adjustment = int(Path("/proc/self/oom_score_adj").read_text().strip())
        if not -1000 <= adjustment < 1000:
            raise ValueError("worker supervisor requires a nonmaximum OOM adjustment")
    except (OSError, ValueError):
        marker = env.get("CODE_INTEL_CHILD_REFUSAL_MARKER")
        if marker:
            Path(marker).write_text("refused\n")
        raise
    return cap


def read_result(path: Path) -> dict:
    """A clean worker exit also carries MCP errors; validate its response."""
    with path.open("rb") as stream:
        payload = stream.read(MAX_RESPONSE + 1)
    if not payload or len(payload) > MAX_RESPONSE:
        raise ValueError("missing or oversized worker response")
    result = json.loads(payload)
    if not isinstance(result, dict) or result.get("isError") is not False:
        raise ValueError("worker returned an error or invalid MCP response")
    if not isinstance(result.get("content"), list):
        raise ValueError("worker response has no MCP content")
    return result


def load_managed() -> dict:
    captured = globals().get("_CAPTURED_MANAGED")
    if captured is not None:
        return captured()
    return runpy.run_path(str(Path(__file__).resolve().parents[1] / "codebase_managed.py"))


def _execute_stock_worker(path: Path, args: argparse.Namespace, cap: int, *, queued_factory=None,
                          queued_native_environment=None, admit=None) -> int:
    if queued_native_environment is not None and queued_factory is None:
        raise ValueError("frozen native environment requires the queued factory")
    with ExitStack() as resources:
        spawn_started = False
        queued = None
        environment = None
        try:
            if cap != JOB_CAP:
                raise ValueError("managed worker requires the full 8 GiB job cap")
            managed = load_managed()
            resources.enter_context(managed["lifecycle_lock"](shared=True))
            settings_path = managed["config_path"](str(path))
            if queued_factory is None:
                config = managed["runtime_config"](settings_path)
            else:
                settings = []
                config = managed["runtime_config"](settings_path, capture=settings.append)
                if len(settings) != 1 or type(settings[0]) is not bytes:
                    raise ValueError("queued worker requires one captured settings document")
                current_environment = managed["native_env"](config)
                if queued_native_environment is None:
                    environment = MappingProxyType(current_environment)
                else:
                    environment = queued_native_environment.frozen
                    canonical = managed["native_env"](config, environment=environment)
                    if dict(environment) != canonical:
                        raise ValueError("frozen native environment paths differ from current settings")
                queued = queued_factory(config, args, cap, settings[0], environment)
                queued.register()
                if admit is not None:
                    # Capacity after registration: a refusal becomes a recorded
                    # preparation refusal (pending, uncharged, no hold), not
                    # startup uncertainty (#5498).
                    admit()
                if queued_native_environment is not None:
                    environment = queued_native_environment.resolve(
                        queued.registration["invocation_id"], dict(os.environ))
            if not Path(args.repo_path).is_absolute() or Path(args.repo_path).resolve(
                strict=True
            ) != Path(config["main"]):
                raise ValueError("worker requires the configured physical main checkout")
            managed["verify_worker_writes"](config, args.persistence == "true")
            managed["verify_cache"](config)
            if queued_native_environment is None:
                managed["ready"](config)
            else:
                managed["ready"](config, environment=environment)
            executable = managed["verified_binary"](Path(config["binary"]), config["build"])
            # Keep the accepted inode through child creation, but close the
            # lifecycle admission lock immediately after Popen, before wait.
            with (
                executable as binary,
                tempfile.TemporaryDirectory(
                    prefix="genesis-worker-", dir=config["cache"]
                ) as directory,
            ):
                managed["require_enabled"](config)
                managed["check_backend"](config)
                request = worker_request(config, args)
                spawn_started = True
                return _spawn_worker(managed, config, binary, request, cap, Path(directory), resources,
                                     queued=queued, environment=environment)
        except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
            if queued is not None and queued.registration is not None and not spawn_started:
                queued.refuse_preparation()
            elif queued_factory is None and not spawn_started:
                marker = os.environ.get("CODE_INTEL_CHILD_REFUSAL_MARKER")
                if marker:
                    Path(marker).write_text("refused\n")
            raise


def _spawn_worker(
    managed: dict, config: dict, executable, request: str, cap: int, directory: Path, admission: ExitStack,
    *, queued=None, environment=None,
) -> int:
    response = Path(directory) / "response.json"
    command = [
        f"/proc/self/fd/{executable.fileno()}",
        "cli",
        "--index-worker",
        "--index-worker-build",
        config["build"],
        "index_repository",
        request,
        "--response-out",
        str(response),
        "--index-worker-memory-budget-bytes",
        str(cap * 3 // 4),
    ]
    if queued is not None:
        provider_ok = False
        try:
            report = queued.native(command, executable, after_spawn=admission.close,
                                   pass_fds=(executable.fileno(),), env=environment,
                                   cwd=config["main"])
            if report["outcome"] != "complete" or report["payload_returncode"] != 0:
                return 111
            result = read_result(response)
            provider_ok = True
            print(json.dumps(result))
            return 0
        finally:
            if queued.report is not None:
                queued.terminal(provider_ok=provider_ok)
    process = subprocess.Popen(
        ["/bin/bash", str(Path(__file__).with_name("code_intel_index.sh")),
         "--exec-indexer-with-oom-adj", *command],
        pass_fds=(executable.fileno(),),
        env=managed["native_env"](config),
        cwd=config["main"],
    )
    admission.close()
    rc = process.wait()
    if rc != 0:
        return 111  # failure, never queue deferral/partial-success codes
    print(json.dumps(read_result(response)))
    return 0


def main(argv: list[str] | None = None, *, queued_factory=None, queued_native_environment=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-path", required=True)
    parser.add_argument("--mode", choices=("fast", "moderate", "full"), required=True)
    parser.add_argument("--persistence", choices=("true", "false"), required=True)
    parser.add_argument("--managed-config", required=True)
    args = parser.parse_args(argv)
    try:
        if not Path(args.repo_path).is_absolute():
            raise ValueError("repository path must be absolute")
        cap = verify_scope(dict(os.environ), headroom=queued_factory is None)
        admit = None if queued_factory is None else (lambda: verify_scope(dict(os.environ)))
        if queued_native_environment is not None:
            return _execute_stock_worker(Path(args.managed_config), args, cap,
                                         queued_factory=queued_factory,
                                         queued_native_environment=queued_native_environment,
                                         admit=admit)
        if queued_factory is None:
            return _execute_stock_worker(Path(args.managed_config), args, cap)
        return _execute_stock_worker(Path(args.managed_config), args, cap,
                                     queued_factory=queued_factory, admit=admit)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        if queued_native_environment is not None:
            # The private captured reporter owns class-only error diagnostics.
            raise
        print(f"code-intel: stock worker refused/failed: {exc}", file=sys.stderr)
        return 111


if __name__ == "__main__":
    raise SystemExit(main())
