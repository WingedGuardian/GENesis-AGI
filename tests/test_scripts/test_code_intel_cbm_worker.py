"""Stock worker transport errors must never consume a queued refresh."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import runpy
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

from tests.test_scripts.managed_code_intel_fixture import qualify_bytes

HELPER = Path(__file__).resolve().parents[2] / "scripts/lib/code_intel_cbm_worker.py"
SPEC = importlib.util.spec_from_file_location("cbm_worker", HELPER)
assert SPEC and SPEC.loader
worker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(worker)


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"not json",
        b"[]",
        b"{}",
        b'{"isError": true,"content":[]}',
        b'{"isError":0,"content":[]}',
        b'{"isError":false}',
        b"x" * (worker.MAX_RESPONSE + 1),
    ],
)
def test_invalid_or_failed_response_refuses(payload, tmp_path):
    response = tmp_path / "result"
    response.write_bytes(payload)
    with pytest.raises(ValueError):
        worker.read_result(response)


def test_successful_transport_with_tool_error_fails(tmp_path, monkeypatch):
    """Worker protocol deliberately returns zero for a valid MCP error."""
    _fake_worker(tmp_path, monkeypatch, error=True)
    with pytest.raises(ValueError, match="error"):
        worker._execute_stock_worker(tmp_path / "settings", _args(tmp_path), 8 * 1024**3)


def _args(tmp_path):
    return SimpleNamespace(repo_path=str(tmp_path), mode="full", persistence="false")


def _main_args(tmp_path):
    return ["--managed-config", str(tmp_path / "settings"), "--repo-path", str(tmp_path),
            "--mode", "full", "--persistence", "false"]


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("error_type", [OSError, ValueError, RuntimeError,
                                      worker.sqlite3.Error, worker.subprocess.SubprocessError])
def test_main_preserves_default_errors_and_propagates_private_reporter_errors(
        tmp_path, monkeypatch, capsys, private, error_type):
    message = "synthetic-private-preparation-detail"

    def refuse(env, **kwargs):
        raise error_type(message)

    monkeypatch.setattr(worker, "verify_scope", refuse)
    if private:
        with pytest.raises(error_type, match=message):
            worker.main(_main_args(tmp_path), queued_native_environment=object())
        assert capsys.readouterr().err == ""
    else:
        assert worker.main(_main_args(tmp_path)) == 111
        assert message in capsys.readouterr().err


def _fake_worker(tmp_path, monkeypatch, *, error=False, rc=0, variant="", index_policy=None,
                 version=None):
    binary = tmp_path / "binary"
    expected_args = dict(repo_path=str(tmp_path), mode="full", persistence=False)
    if index_policy is not None:
        expected_args["_cbm_index_policy"] = dict(index_policy)
    binary.write_text(
        "#!/usr/bin/python3\nimport json,sys\n"
        "import hashlib\n"
        "assert sys.argv[1:3]==['cli','--index-worker']\n"
        "assert sys.argv[sys.argv.index('--index-worker-build')+1]==hashlib.sha256(open(sys.argv[0],'rb').read()).hexdigest()\n"
        "out=sys.argv.index('--response-out')\n"
        "assert out==sys.argv.index('--index-worker-build')+4\n"
        f"assert sys.argv[out-1]=={json.dumps(expected_args)!r}\n"
        "response=sys.argv[sys.argv.index('--response-out')+1]\n"
        "open(response,'w').write(json.dumps("
        + repr({"isError": error, "content": [{"type": "text", "text": "ok"}]})
        + f"))\nsys.exit({rc})\n# fixture {variant}\n"
    )
    binary.chmod(0o700)
    monkeypatch.setattr(worker, "BUILD", hashlib.sha256(binary.read_bytes()).hexdigest())
    digest, = qualify_bytes(monkeypatch, worker.qualified_release, binary.read_bytes())
    records = dict(worker.RELEASES)
    record = dict(records[digest], index_policy=index_policy)
    if version:
        record.update(version=version, worker=f"v{version}-stock-worker")
    records[digest] = MappingProxyType(record)
    monkeypatch.setattr(worker, "RELEASES", MappingProxyType(records))
    managed = runpy.run_path(str(HELPER.parents[1] / "codebase_managed.py"))
    qualify_bytes(monkeypatch, managed["qualified_release"], binary.read_bytes())
    config = dict(
        binary=str(binary), main=str(tmp_path), cache=str(tmp_path), runtime=str(tmp_path), build=worker.BUILD
    )
    managed.update(
        runtime_config=lambda path: config,
        verify_cache=lambda config: None,
        ready=lambda config: None,
        require_enabled=lambda config: None,
        check_backend=lambda config: "123",
        lifecycle_lock=lambda shared: managed["file_lock"](tmp_path / "lock", shared=shared),
    )
    monkeypatch.setattr(worker, "load_managed", lambda: managed)


@pytest.mark.parametrize("file_digest", [True, False])
def test_verified_inode_exec_and_response_cleanup(tmp_path, monkeypatch, capsys, file_digest):
    if not file_digest:
        monkeypatch.delattr(hashlib, "file_digest", raising=False)
    _fake_worker(tmp_path, monkeypatch)
    assert worker._execute_stock_worker(tmp_path / "settings", _args(tmp_path), 8 * 1024**3) == 0
    assert json.loads(capsys.readouterr().out)["isError"] is False
    assert not list(tmp_path.glob("genesis-worker-*"))


@pytest.mark.parametrize("files,source", [("off", "off"), ("1", "1048576"), ("10000000", "1")])
def test_release_policy_reaches_executable(tmp_path, monkeypatch, files, source):
    policy = MappingProxyType(dict(index_max_files=files, index_max_source_mb=source))
    _fake_worker(tmp_path, monkeypatch, index_policy=policy)
    assert worker._execute_stock_worker(tmp_path / "settings", _args(tmp_path), worker.JOB_CAP) == 0


@pytest.mark.parametrize(("rss", "duration"), [
    ("6144", "3600"), ("64", "1"), ("1048576", "86400"), ("off", "off"),
])
def test_four_key_worker_policy_reaches_executable(tmp_path, monkeypatch, rss, duration):
    policy = MappingProxyType(dict(index_max_files="21200", index_max_source_mb="300",
                                   index_max_rss_mb=rss, index_max_duration_seconds=duration))
    _fake_worker(tmp_path, monkeypatch, index_policy=policy, version="0.13.0")
    assert worker._execute_stock_worker(tmp_path / "settings", _args(tmp_path), worker.JOB_CAP) == 0


@pytest.mark.parametrize("update", [
    {"index_max_rss_mb": "63"}, {"index_max_rss_mb": "1048577"},
    {"index_max_duration_seconds": "86401"}, {"index_max_duration_seconds": "0"},
    {"index_max_duration_seconds": 60}, {"index_max_rss_mb": "６４"},
    {"unknown": "1"}, {}, None,
])
def test_four_key_worker_requires_exact_limits(tmp_path, monkeypatch, update):
    policy = dict(index_max_files="21200", index_max_source_mb="300")
    if update:
        policy.update(index_max_rss_mb="6144", index_max_duration_seconds="3600")
        policy.update(update)
    _fake_worker(tmp_path, monkeypatch, index_policy=None if update is None else MappingProxyType(policy),
                 version="0.13.0")
    with pytest.raises(ValueError, match="worker index policy"):
        worker.worker_request({"build": worker.BUILD, "main": str(tmp_path)}, _args(tmp_path))


@pytest.mark.parametrize("policy", [
    {"index_max_files": "1"},
    {"index_max_files": "1", "index_max_source_mb": "1", "extra": "1"},
    {"index_max_files": 1, "index_max_source_mb": "1"},
    {"index_max_files": "10000001", "index_max_source_mb": "1"},
    {"index_max_files": "1", "index_max_source_mb": "1048577"},
    {"index_max_files": "0", "index_max_source_mb": "1"},
    {"index_max_files": "１", "index_max_source_mb": "1"},
])
def test_invalid_release_policy_refuses_before_launch(tmp_path, monkeypatch, policy):
    _fake_worker(tmp_path, monkeypatch, index_policy=MappingProxyType(policy))

    def must_not_launch(*args, **kwargs):
        pytest.fail("invalid worker policy reached spawn")

    monkeypatch.setattr(worker, "_spawn_worker", must_not_launch)
    with pytest.raises(ValueError, match="worker index policy"):
        worker._execute_stock_worker(tmp_path / "settings", _args(tmp_path), worker.JOB_CAP)
    assert not list(tmp_path.glob("genesis-worker-*"))


@pytest.mark.parametrize("rc", [1, 3, 4, 5, 75, 125])
def test_process_failures_are_never_queue_partial_success_or_deferral(rc, tmp_path, monkeypatch):
    _fake_worker(tmp_path, monkeypatch, rc=rc)
    assert worker._execute_stock_worker(tmp_path / "settings", _args(tmp_path), 8 * 1024**3) == 111
    assert not list(tmp_path.glob("genesis-worker-*"))


def test_pin_mismatch_refuses_before_spawn(tmp_path, monkeypatch):
    _fake_worker(tmp_path, monkeypatch)
    worker.load_managed()["runtime_config"](tmp_path / "settings")["build"] = "0" * 64
    with pytest.raises(ValueError, match="unsupported"):
        worker._execute_stock_worker(tmp_path / "settings", _args(tmp_path), 8 * 1024**3)
    assert not list(tmp_path.glob("genesis-worker-*"))


def test_standalone_invocation_cannot_bypass_scope_admission(tmp_path, monkeypatch):
    for key in [
        "CODE_INTEL_CHILD_CAP_BYTES",
        "CODE_INTEL_CHILD_RESERVE_BYTES",
        "CODE_INTEL_CHILD_SCOPE_UNIT",
    ]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        worker, "_execute_stock_worker", lambda *args: pytest.fail("unadmitted spawn")
    )
    assert (
        worker.main(_main_args(tmp_path))
        == 111
    )


def test_second_admission_refusal_keeps_attempt_uncharged(tmp_path, monkeypatch):
    marker = tmp_path / "refusal"
    monkeypatch.setenv("CODE_INTEL_CHILD_REFUSAL_MARKER", str(marker))
    # Empty cap is a genuine admission refusal before a worker is launched.
    monkeypatch.delenv("CODE_INTEL_CHILD_CAP_BYTES", raising=False)
    monkeypatch.setattr(
        worker, "_execute_stock_worker", lambda *args: pytest.fail("unadmitted spawn")
    )
    assert (
        worker.main(_main_args(tmp_path))
        == 111
    )
    assert marker.read_text() == "refused\n"
