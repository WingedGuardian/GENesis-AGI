"""Real captured runner, native queue, disposable managed provider."""
import fcntl
import json
import subprocess
from pathlib import Path

import pytest

from tests.test_scripts.code_intel_consumer_fixture import (
    _commit_fixture,
    build_consumer,
    install_provider,
)
from tests.test_scripts.test_code_intel_source import isolated_modules as isolated_modules
from tests.test_scripts.test_index_marker_legs import queue as queue  # noqa: F401


@pytest.fixture
def consumer(queue, tmp_path, monkeypatch):
    monkeypatch.delenv("GENESIS_GITNEXUS_INDEXING", raising=False)
    return build_consumer(queue, tmp_path, monkeypatch, install_provider)


def test_default_preserves_mixed_requests_and_settles_abandoned_claim(consumer):
    q = consumer.queue
    q.write_marker(consumer.repo, "both", "fast")
    q.claim_native(consumer.hash, provider="cbm")
    result = consumer.run()
    assert result.returncode == 0, result.stderr
    assert q.get_inflight(consumer.hash) is None
    assert {(r["provider"], r["attempts"]) for r in q.list_markers()} == {
        ("cbm", 0), ("gitnexus", 0)
    }
    assert not consumer.events()


def test_explicit_refresh_exactly_once_even_with_rollback(consumer):
    q = consumer.queue
    q.stamp_full(consumer.hash)
    q.write_marker(consumer.repo, "gitnexus", "fast")
    other = str(consumer.directory / "other")
    Path(other).mkdir()
    q.write_marker(other, "cbm", "fast")
    result = consumer.run("--refresh-cbm", consumer.repo, GENESIS_GITNEXUS_INDEXING="1")
    assert result.returncode == 0, result.stderr
    assert "CBM refresh completed" in result.stdout
    assert consumer.events() == [{"repo": consumer.repo, "provider": "cbm", "mode": "fast"}]
    assert {(r["repo_path"], r["provider"]) for r in q.list_markers()} == {
        (other, "cbm"), (consumer.repo, "gitnexus")
    }
    q.write_marker(consumer.repo, "cbm", "fast")
    assert consumer.run().returncode == 0
    assert len(consumer.events()) == 1
    assert consumer.run(GENESIS_GITNEXUS_INDEXING="1").returncode == 0
    assert [event["provider"] for event in consumer.events()] == ["cbm", "gitnexus"]
    assert all(r["provider"] == "cbm" for r in q.list_markers())


def test_explicit_refresh_keeps_strict_idle_and_does_not_authorize_retry(consumer):
    q = consumer.queue
    q.write_marker(consumer.repo, "cbm", "fast")
    result = consumer.run("--refresh-cbm", consumer.repo, CODE_INTEL_RUNNER_RELAX_AFTER_S="0",
                          CODE_INTEL_FAKE_CLAUDE_CPU="95")
    assert result.returncode == 75
    assert consumer.run().returncode == 0
    assert not consumer.events()
    assert [r["attempts"] for r in q.list_markers()] == [0]


def test_disabled_refresh_does_not_enqueue_or_dispatch(consumer):
    (consumer.directory / ".genesis/codebase-memory-mcp.disabled").touch()
    result = consumer.run("--refresh-cbm", consumer.repo)
    assert result.returncode == 75, result.stderr
    assert not consumer.events()
    assert not consumer.queue.list_markers()


def test_invalid_selection_cannot_drain_queue(consumer):
    consumer.queue.write_marker(consumer.repo, "both", "fast")
    for args in (("--refresh-cbm",), ("--refresh-cbm", "."), ("--refresh-cbm", "/"),
                 ("--refresh-cbm", consumer.repo, "extra")):
        assert consumer.run(*args, GENESIS_GITNEXUS_INDEXING="1").returncode != 0
    assert not consumer.events()


@pytest.mark.parametrize("scenario", ["resource", "unstarted"])
def test_uncertain_refresh_reports_no_success(consumer, scenario):
    result = consumer.run("--refresh-cbm", consumer.repo, TEST_NATIVE_SCENARIO=scenario)
    assert result.returncode != 0
    assert "CBM refresh completed" not in result.stdout


def test_raw_entry_reenters_capture_and_reports_lock_contention(consumer):
    _commit_fixture(Path(consumer.repo))
    cmd = ["bash", str(consumer.runner), "--refresh-cbm", consumer.repo]
    env = consumer.environment({})
    lock = consumer.directory / ".genesis/locks/code-intel-runner.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        blocked = subprocess.run(cmd, env=env, capture_output=True, timeout=20)
        assert blocked.returncode == 75 and not consumer.events()
        assert consumer.queue.list_markers() == []
    result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert [e["provider"] for e in consumer.events()] == ["cbm"]


def test_consumption_with_recovery_hold_is_not_a_clean_success(consumer):
    wire = consumer.directory / "status"
    wire.write_text(json.dumps(dict(state="observed", recorded_provider_hold=True,
                                    recorded_physical_or_control_hold=False, evidence_pending=False)))
    result = consumer.run("--refresh-cbm", consumer.repo, TEST_FAULT_COMMAND="status-recovery",
                          TEST_WIRE_PATH=str(wire))
    assert result.returncode == 76
    assert len(consumer.events()) == 1
    assert not consumer.queue.list_markers()
    assert "CBM refresh completed" not in result.stdout
