"""Owned future-capability simulations use the real queue and harmless providers.

An owned harmless runner copy omits its decisive readiness fence before capture;
shipped readiness stays off. Real typed transitions exercise explicit transport
faults; owner source/registration/intent, manager/kernel and waits are synthetic.
"""

import fcntl
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.test_scripts.code_intel_consumer_fixture import build_consumer, install_provider
from tests.test_scripts.managed_code_intel_fixture import configured_sentinel
from tests.test_scripts.test_code_intel_orphan_cli import reserve_dead_owner
from tests.test_scripts.test_code_intel_source import isolated_modules as isolated_modules
from tests.test_scripts.test_index_marker_legs import queue as queue  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def consumer(queue, tmp_path, monkeypatch):
    # Keep the existing two-leg fault matrix exercising the queue and owner.
    # Only this synthetic checkout selects CBM alongside GitNexus. The shipped
    # selector and one-shot CLI run unmodified in test_supervised_cbm.py.
    monkeypatch.setenv("GENESIS_GITNEXUS_INDEXING", "1")
    case = build_consumer(queue, tmp_path, monkeypatch, install_provider)
    script = case.runner.read_text()
    selector = '_selected "$provider" "$listed_repo" || continue'
    assert script.count(selector) == 1
    case.runner.write_text(script.replace(selector, '[[ "$provider" == cbm ]] || ' + selector))
    return case


def _history(consumer):
    with sqlite3.connect(consumer.queue.database_path()) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute("SELECT * FROM executions ORDER BY execution_seq")]


@pytest.mark.parametrize("value", [None, "0", "invalid"])
def test_retired_gitnexus_reconciles_without_blocking_simulated_cbm(consumer, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("GENESIS_GITNEXUS_INDEXING")
    else:
        monkeypatch.setenv("GENESIS_GITNEXUS_INDEXING", value)
    q = consumer.queue
    q.write_marker(consumer.repo, "both", "fast")
    q.stamp_full(consumer.hash)
    # An old owner exited between its claim and launch reservation.
    q.claim_native(consumer.hash, provider="gitnexus")
    for _ in range(2):
        result = consumer.run()
        assert result.returncode == 0, result.stderr
        assert q.get_inflight(consumer.hash) is None
        assert [(row["provider"], row["attempts"]) for row in q.list_markers()] == [("gitnexus", 0)]
        assert [(row["provider"], row["typed_applied_state"]) for row in _history(consumer)] == [
            ("gitnexus", "pending"), ("cbm", "consumed")
        ]
    assert consumer.events() == [{"repo": consumer.repo, "provider": "cbm", "mode": "fast"}]
    assert consumer.run(GENESIS_GITNEXUS_INDEXING="1").returncode == 0
    assert [event["provider"] for event in consumer.events()] == ["cbm", "gitnexus"]
    assert q.list_markers() == []


def test_two_provider_successes_settle_independent_execution_once(consumer):
    q = consumer.queue
    q.write_marker(consumer.repo, "both", "fast")
    q.stamp_full(consumer.hash)
    result = consumer.run()
    assert result.returncode == 0, result.stderr
    assert consumer.events() == [
        {"repo": consumer.repo, "provider": "cbm", "mode": "fast"},
        {"repo": consumer.repo, "provider": "gitnexus", "mode": "fast"},
    ]
    assert q.list_markers() == [] and q.get_inflight(consumer.hash) is None
    assert [row["typed_applied_state"] for row in _history(consumer)] == ["consumed", "consumed"]
    assert consumer.run().returncode == 0 and len(consumer.events()) == 2


@pytest.mark.parametrize('command', ['reconcile-inflight', 'reconcile-native', 'list-legs',
                                     'claim', 'claim-native', 'should-escalate'])
def test_busy_queue_defers_the_tick_instead_of_failing_it(consumer, command):
    """Retain the parent claim identity; its actual endpoint is now native."""
    q = consumer.queue
    q.write_marker(consumer.repo, 'cbm', 'fast')
    endpoint = 'claim-native' if command == 'claim' else command
    result = _fault(consumer, endpoint, b'', 75)
    assert result.returncode == 0 and not consumer.events(), result.stderr
    log = (consumer.directory/'.genesis/code-intelligence-runner.log').read_text()
    assert 'queue busy at' in log
    rows = q.list_markers()
    assert len(rows) == 1 and rows[0]['attempts'] == 0 and rows[0]['mode'] == 'fast'
    assert q.get_inflight(consumer.hash) is None
    history = _history(consumer)
    assert [row['typed_applied_state'] for row in history] == (
        ['pending'] if command == 'should-escalate' else [])
    assert all(row['scalar_action'] is None and row['typed_charged_attempts'] == 0 for row in history)


def test_busy_apply_retains_the_decision_and_the_next_tick_replays_it(consumer):
    """Unacknowledged typed apply stops76; retained facts settle without resend."""
    q = consumer.queue
    q.write_marker(consumer.repo, 'gitnexus', 'fast')
    first = consumer.run(TEST_DEFER_NATIVE_APPLY='1')
    assert first.returncode == 76 and len(consumer.events()) == 1, first.stderr
    assert q.get_inflight(consumer.hash) is not None
    row = _history(consumer)[0]
    assert all(row[key] is not None for key in ('terminal', 'cleanup_proof', 'control_closure'))
    assert row['typed_applied_state'] is None and row['scalar_action'] is None
    second = consumer.run()
    assert second.returncode == 0 and len(consumer.events()) == 1, second.stderr
    assert q.list_markers() == [] and q.get_inflight(consumer.hash) is None
    assert _history(consumer)[0]['typed_applied_state'] == 'consumed'


@pytest.mark.parametrize('boundary', ['disablement', 'escalation'])
def test_busy_native_reconciliation_after_claim_defers_without_launch(consumer, boundary):
    q = consumer.queue
    q.write_marker(consumer.repo, 'cbm', 'fast')
    witness = consumer.directory/'reconcile-busy-observation'
    env = dict(TEST_BUSY_CLAIM_RECONCILIATION='1', TEST_RECONCILE_WITNESS=str(witness))
    if boundary == 'disablement':
        env['TEST_DISABLE_BEFORE_CLAIM'] = str(consumer.directory/'.genesis/codebase-memory-mcp.disabled')
    else:
        output = consumer.directory/'escalation-busy.bin'
        output.write_bytes(b'')
        env.update(TEST_FAULT_COMMAND='should-escalate', TEST_WIRE_PATH=str(output), TEST_FAULT_STATUS='75')
    result = consumer.run(**env)
    assert result.returncode == 0 and witness.read_text() == 'busy after claim', result.stderr
    assert not consumer.events() and q.get_inflight(consumer.hash)['protocol'] == 3
    row = _history(consumer)[0]
    assert row['typed_applied_state'] is None and row['scalar_action'] is None
    assert row['launch_reservation'] is None and row['typed_charged_attempts'] is None
    assert row['attempts'] == 0


@pytest.mark.parametrize("provider", ["cbm", "gitnexus"])
@pytest.mark.parametrize("rc", ["1", "4", "5"])
def test_single_provider_failure_charges_only_its_leg(consumer, rc, provider):
    q = consumer.queue
    q.write_marker(consumer.repo, "both", "fast")
    q.stamp_full(consumer.hash)
    result = consumer.run(**{"TEST_" + provider.upper() + "_RC": rc})
    assert result.returncode == 0, result.stderr
    rows = q.list_markers()
    assert len(consumer.events()) == 2
    assert len(rows) == 1 and rows[0]["provider"] == provider and rows[0]["attempts"] == 1
    history = _history(consumer)
    assert [row["typed_charged_attempts"] for row in history] == (
        [1, 0] if provider == "cbm" else [0, 1]
    )
    assert [row["typed_applied_state"] for row in history] == (
        ["pending", "consumed"] if provider == "cbm" else ["consumed", "pending"]
    )


def test_list_error_stops_tick_before_any_claim_or_provider(consumer):
    q = consumer.queue
    q.write_marker(consumer.repo, "both", "fast")
    before = [
        {key: value for key, value in row.items() if key != "age_s"} for row in q.list_markers()
    ]
    output = consumer.directory / "failed-list.bin"
    output.write_bytes(b"complete-looking-but-untrusted\0")
    result = consumer.run(
        TEST_FAULT_COMMAND="list-legs", TEST_WIRE_PATH=str(output), TEST_FAULT_STATUS="2"
    )
    assert result.returncode == 76 and not consumer.events(), result.stderr
    assert [
        {key: value for key, value in row.items() if key != "age_s"} for row in q.list_markers()
    ] == before
    assert _history(consumer) == []


def _wire(*fields):
    return (
        b"\0".join(field.encode() if isinstance(field, str) else field for field in fields) + b"\0"
    )


def _fault(consumer, command, raw, status, *, after=False):
    output = consumer.directory / "wire-fault.bin"
    output.write_bytes(raw)
    witness = Path(str(output) + ".injected.json")
    witness.unlink(missing_ok=True)
    result = consumer.run(
        TEST_FAULT_COMMAND=command,
        TEST_WIRE_PATH=str(output),
        TEST_FAULT_STATUS=str(status),
        TEST_FAULT_AFTER_REAL="1" if after else "0",
    )
    assert witness.is_file(), "the requested fault was not injected"
    assert json.loads(witness.read_text()) == {
        "command": command,
        "raw_hex": raw.hex(),
        "status": status,
        "real_status": 0 if after else None,
    }
    return result


def test_empty_list_is_quiet_only_in_the_owned_capability_fixture(consumer):
    consumer.queue._prepare()
    result = consumer.run()
    assert result.returncode == 0 and not consumer.events(), result.stderr
    assert _history(consumer) == []
    assert not list((consumer.directory / ".genesis").glob(".code-intel-output.*.tmp"))


@pytest.mark.parametrize("status", [1, 2, 143])
@pytest.mark.parametrize("payload", ["empty", "complete", "partial"])
def test_list_process_error_cannot_become_an_empty_or_partial_success(consumer, status, payload):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    raw = _wire("1", "pending", consumer.hash, consumer.repo, "gitnexus", "0")
    raw = b"" if payload == "empty" else raw[:-1] if payload == "partial" else raw
    result = _fault(consumer, "list-legs", raw, status)
    assert result.returncode == 76 and not consumer.events(), result.stderr
    assert len(q.list_markers()) == 1 and _history(consumer) == []


@pytest.mark.parametrize(
    "kind",
    ["unterminated", "extra", "missing", "version", "type", "hash", "repo", "provider", "age"],
)
def test_invalid_later_list_record_prevents_every_claim(consumer, kind):
    q = consumer.queue
    q.write_marker(consumer.repo, "both", "fast")
    first = ["1", "pending", consumer.hash, consumer.repo, "cbm", "0"]
    second = ["1", "pending", consumer.hash, consumer.repo, "gitnexus", "0"]
    if kind in ("version", "type", "hash", "repo", "provider", "age"):
        index = {"version": 0, "type": 1, "hash": 2, "repo": 3, "provider": 4, "age": 5}[kind]
        second[index] = "" if kind == "repo" else "bad"
    raw = _wire(*first, *second)
    if kind == "unterminated":
        raw = raw[:-1]
    if kind == "extra":
        raw += b"\0"
    if kind == "missing":
        raw = _wire(*first, *second[:-1])
    result = _fault(consumer, "list-legs", raw, 0)
    assert result.returncode == 76 and not consumer.events(), result.stderr
    assert len(q.list_markers()) == 2 and _history(consumer) == []


@pytest.mark.parametrize(
    "age",
    [
        "",
        "-1",
        "+1",
        "00",
        "01",
        " 1",
        "1\n",
        "0x10",
        "1e2",
        "١",
        "9223372036854775808",
        "18446744073709551615",
        "$(printf injected)",
    ],
)
def test_noncanonical_or_unrepresentable_age_is_never_arithmetic(consumer, age):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    raw = _wire("1", "pending", consumer.hash, consumer.repo, "gitnexus", age)
    result = _fault(consumer, "list-legs", raw, 0)
    assert result.returncode == 76 and not consumer.events(), result.stderr
    assert _history(consumer) == []


@pytest.mark.parametrize("age", ["0", "1", "9223372036854775807"])
def test_canonical_boundary_age_roundtrips_before_idle_use(consumer, age):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    raw = _wire("1", "pending", consumer.hash, consumer.repo, "gitnexus", age)
    result = _fault(consumer, "list-legs", raw, 0)
    assert result.returncode == 0 and len(consumer.events()) == 1, result.stderr
    assert q.list_markers() == []


@pytest.mark.parametrize("kind", ["empty", "unterminated", "wrong-hash", "wrong-provider", "extra"])
def test_predicate_one_requires_complete_matching_unclaimed_ack(consumer, kind):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    fields = ["1", "unclaimed", consumer.hash, "gitnexus"]
    if kind == "wrong-hash":
        fields[2] = ("1" if fields[2][0] == "0" else "0") + fields[2][1:]
    if kind == "wrong-provider":
        fields[3] = "cbm"
    raw = _wire(*fields)
    if kind == "empty":
        raw = b""
    if kind == "unterminated":
        raw = raw[:-1]
    if kind == "extra":
        raw += b"\0"
    result = _fault(consumer, "claim-native", raw, 1)
    assert result.returncode == 76 and not consumer.events(), result.stderr
    assert len(q.list_markers()) == 1 and _history(consumer) == []


def test_complete_matching_unclaimed_ack_is_a_predicate(consumer):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    result = _fault(consumer, "claim-native", _wire("1", "unclaimed", consumer.hash, "gitnexus"), 1)
    assert result.returncode == 0 and not consumer.events(), result.stderr
    assert len(q.list_markers()) == 1 and _history(consumer) == []
    # A held provider is no longer skipped silently (#5498).
    log = (consumer.directory / ".genesis/code-intelligence-runner.log").read_text()
    assert ("native request not claimable (held, in flight, or no longer pending): "
            + consumer.repo + " (tools=gitnexus) - see status-recovery") in log
    assert _alerts(consumer) == []  # not held (#5543): in flight or no longer pending


def _alerts(consumer):
    return [json.loads(path.read_text())
            for path in (consumer.directory / ".genesis/alerts/queue").glob("*.json")]


def test_deferral_age_never_creates_or_converts_the_queue(queue):
    """CodeRabbit on #5542: the read-only verb answers 0 without creating or converting state."""
    path = queue.database_path()
    home = Path(os.environ["GENESIS_HOME"])

    def state():
        return sorted(str(p.relative_to(home)) for p in home.rglob("*")) if home.exists() else []

    assert not path.exists()
    before = state()
    assert queue.deferred_seconds("4408aa696643ed00", "cbm") == 0
    assert state() == before  # no queue, lock file or directory created
    queue._connect().close()  # an older (untyped) schema, as the creating connector leaves it
    with sqlite3.connect(path) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
    assert version != queue._recovery.SCHEMA_VERSION
    before, data = state(), path.read_bytes()
    assert queue.deferred_seconds("4408aa696643ed00", "cbm") == 0
    assert state() == before and path.read_bytes() == data  # not converted, no sidecar left
    db = queue._read_only_queue()
    try:  # rows address columns by name, as every queue reader expects (provider_state, executions)
        assert db.execute("SELECT 7 AS seven").fetchone()["seven"] == 7
    finally:
        db.close()


def test_deferral_clock_resets_after_a_budget_exhausted_request(consumer):
    """Codex on #5542: a replacement request never inherits an exhausted request's clock."""
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    assert consumer.run(TEST_GITNEXUS_RC="1").returncode == 0
    with sqlite3.connect(q.database_path()) as db:  # the old request ended on its last attempt, 3 h ago
        db.execute("UPDATE executions SET disposition='budget-exhausted', control_closure=json_set("
                   "control_closure,'$.recorded_at',json_extract(control_closure,'$.recorded_at')-10800)")
    assert q.deferred_seconds(consumer.hash, "gitnexus") == 0
    assert consumer.run(TEST_GITNEXUS_RC="1").returncode == 0  # the replacement's first refusal
    assert 0 <= q.deferred_seconds(consumer.hash, "gitnexus") < 600
    assert _alerts(consumer) == []


@pytest.mark.parametrize("seconds", ["7199", "7200"])
def test_attempts_pending_for_two_hours_queue_one_alert(consumer, seconds):
    """#5498: attempts that keep ending pending for 2 h alert once per request."""
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    output = consumer.directory / "wire-fault.bin"
    output.write_bytes(_wire("1", "deferral-age", consumer.hash, "gitnexus", seconds))
    result = consumer.run(TEST_FAULT_COMMAND="deferral-age", TEST_WIRE_PATH=str(output),
                          TEST_FAULT_STATUS="0", TEST_FAULT_AFTER_REAL="0", TEST_GITNEXUS_RC="1")
    assert result.returncode == 0, result.stderr
    assert _history(consumer)[0]["typed_applied_state"] == "pending"
    alerts = _alerts(consumer)
    if seconds == "7199":
        assert alerts == []
        return
    assert [(a["source"], a["title"], a["dedupe_key"]) for a in alerts] == [
        ("code_intel", "Code-intel indexing deferred",
         "code-intel-deferred:" + consumer.hash + ":gitnexus")]
    assert consumer.repo in alerts[0]["body"] and "for 2 h" in alerts[0]["body"]


def test_deferral_clock_starts_at_the_first_unresolved_attempt(consumer):
    """An old request's first refusal does not alert; the clock resets on success."""
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    with sqlite3.connect(q.database_path()) as db:  # waited 3 h for an idle host
        db.execute("UPDATE pending SET requested_at=requested_at-10800")
    result = consumer.run(TEST_GITNEXUS_RC="1")
    assert result.returncode == 0, result.stderr
    assert _history(consumer)[0]["typed_applied_state"] == "pending"
    assert 0 <= q.deferred_seconds(consumer.hash, "gitnexus") < 600
    assert _alerts(consumer) == []
    with sqlite3.connect(q.database_path()) as db:  # that attempt was 2 h ago
        db.execute("UPDATE executions SET control_closure=json_set(control_closure,'$.recorded_at',"
                   "json_extract(control_closure,'$.recorded_at')-7300)")
    assert q.deferred_seconds(consumer.hash, "gitnexus") >= 7200
    # The real deferral-age verb, its framing and the runner's parse, end to end.
    result = consumer.run(TEST_GITNEXUS_RC="1")
    assert result.returncode == 0, result.stderr
    assert [row["typed_applied_state"] for row in _history(consumer)] == ["pending", "pending"]
    alerts = _alerts(consumer)
    assert [a["dedupe_key"] for a in alerts] == ["code-intel-deferred:" + consumer.hash + ":gitnexus"]
    assert "for 2 h" in alerts[0]["body"]
    log = (consumer.directory / ".genesis/code-intelligence-runner.log").read_text()
    assert "deferral age unavailable" not in log
    result = consumer.run()
    assert result.returncode == 0, result.stderr
    assert _history(consumer)[-1]["typed_applied_state"] == "consumed"
    assert q.deferred_seconds(consumer.hash, "gitnexus") == 0


def test_provider_held_never_creates_or_converts_the_queue(queue):
    """The hold check is read-only: no queue holds nothing, and an older queue is not converted."""
    path = queue.database_path()
    home = Path(os.environ["GENESIS_HOME"])

    def state():
        return sorted(str(p.relative_to(home)) for p in home.rglob("*")) if home.exists() else []

    before = state()
    assert queue.provider_held("4408aa696643ed00", "cbm") is False
    assert state() == before and not path.exists()
    queue._connect().close()  # an older (untyped) schema, as the creating connector leaves it
    before, data = state(), path.read_bytes()
    assert queue.provider_held("4408aa696643ed00", "cbm") is False
    assert state() == before and path.read_bytes() == data


def _hold(consumer, kind):
    """Record (or clear) a safety hold through the queue's own writer, so provider_state
    advances exactly as a real hazard does (by-name readers then see the row)."""
    q = consumer.queue
    db = q._connect()
    try:
        with q._transaction(db):
            for row in db.execute("SELECT * FROM executions").fetchall():
                before = dict(row)
                db.execute("UPDATE executions SET safety_kind=? WHERE execution_seq=?",
                           (kind, row["execution_seq"]))
                after = dict(db.execute("SELECT * FROM executions WHERE execution_seq=?",
                                        (row["execution_seq"],)).fetchone())
                q._recovery.note_transition(db, before, after)
        if kind is not None:
            assert db.execute("SELECT hazard_revision FROM provider_state").fetchone()[0] >= 1
    finally:
        db.close()


def test_recorded_provider_hold_queues_one_alert_until_cleared(consumer):
    """#5543: a claim refused because the provider is held alerts right away."""
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    assert consumer.run(TEST_GITNEXUS_RC="1").returncode == 0
    assert q.provider_held(consumer.hash, "gitnexus") is False
    _hold(consumer, "resource")
    assert q.provider_held(consumer.hash, "gitnexus") is True
    for _ in range(2):  # the second tick finds the key still queued
        result = consumer.run()
        assert result.returncode == 0, result.stderr
        assert len(consumer.events()) == 1 and len(_history(consumer)) == 1
        alerts = _alerts(consumer)
        assert [(a["source"], a["title"], a["dedupe_key"]) for a in alerts] == [
            ("code_intel", "Code-intel provider held", "code-intel-held:" + consumer.hash + ":gitnexus")]
        body = alerts[0]["body"]
        assert consumer.repo in body and "status-recovery --repo" in body and "accept-retry" in body
        assert "unbound possible writer prevents retry" in body  # the one hold retry cannot clear
        quoted = body.split("status-recovery --repo ", 1)[1].split(" --provider ", 1)[0]
        parsed = subprocess.run(["bash", "-c", 'eval "set -- $1"; printf %s "$1"', "-", quoted],
                                capture_output=True, text=True, check=True).stdout
        assert parsed == consumer.repo  # the printed command is safe to paste
    for path in (consumer.directory / ".genesis/alerts/queue").glob("*.json"):
        path.unlink()
    _hold(consumer, None)
    result = _fault(consumer, "claim-native", _wire("1", "unclaimed", consumer.hash, "gitnexus"), 1)
    assert result.returncode == 0, result.stderr
    assert _alerts(consumer) == []
    log = (consumer.directory / ".genesis/code-intelligence-runner.log").read_text()
    assert "hold state unavailable" not in log


@pytest.mark.parametrize("kind", ["malformed", "wrong-hash", "wrong-provider", "arity", "status", "busy"])
def test_unreadable_hold_state_is_logged_and_the_tick_continues(consumer, kind):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    assert consumer.run(TEST_GITNEXUS_RC="1").returncode == 0
    _hold(consumer, "resource")
    fields = ["1", "provider-held", consumer.hash, "gitnexus", "1"]
    if kind == "malformed":
        fields[4] = "yes"
    if kind == "wrong-hash":
        fields[2] = ("1" if fields[2][0] == "0" else "0") + fields[2][1:]
    if kind == "wrong-provider":
        fields[3] = "cbm"
    if kind == "arity":
        fields.append("1")
    status = {"status": 2, "busy": 75}.get(kind, 0)
    result = _fault(consumer, "provider-held", _wire(*fields), status)
    assert result.returncode == 0, result.stderr
    assert _alerts(consumer) == []
    log = (consumer.directory / ".genesis/code-intelligence-runner.log").read_text()
    assert "hold state unavailable: " + consumer.repo + " (tools=gitnexus)" in log


@pytest.mark.parametrize(
    "kind", ["empty", "unterminated", "extra", "mode", "context", "repo", "provider", "hash"]
)
def test_committed_claim_with_invalid_response_never_launches(consumer, kind):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    fields = ["1", "claim", consumer.hash, consumer.repo, "gitnexus", "fast", "opaque"]
    if kind in ("mode", "context", "repo", "provider", "hash"):
        index = {"mode": 5, "context": 6, "repo": 3, "provider": 4, "hash": 2}[kind]
        fields[index] = "" if kind in ("context", "repo") else "bad"
    raw = _wire(*fields)
    if kind == "empty":
        raw = b""
    if kind == "unterminated":
        raw = raw[:-1]
    if kind == "extra":
        raw += b"\0"
    result = _fault(consumer, "claim-native", raw, 0, after=True)
    assert result.returncode == 76 and not consumer.events(), result.stderr
    assert q.get_inflight(consumer.hash)["protocol"] == 3
    assert len(_history(consumer)) == 1 and _history(consumer)[0]["scalar_action"] is None
    assert _history(consumer)[0]["typed_applied_state"] is None


@pytest.mark.parametrize(
    "status,payload",
    [
        (1, "empty"),
        (1, "false"),
        (2, "false"),
        (143, "true"),
        (0, "partial"),
        (0, "wrong-hash"),
        (0, "extra"),
        (0, "bad-bit"),
    ],
)
def test_escalation_error_restores_owned_claim_without_launch(consumer, status, payload):
    q = consumer.queue
    q.write_marker(consumer.repo, "cbm", "fast")
    fields = ["1", "escalation", consumer.hash, "1" if payload == "true" else "0"]
    if payload == "wrong-hash":
        fields[2] = "bad"
    if payload == "bad-bit":
        fields[3] = "01"
    raw = _wire(*fields)
    if payload == "empty":
        raw = b""
    if payload == "partial":
        raw = raw[:-1]
    if payload == "extra":
        raw += b"\0"
    result = _fault(consumer, "should-escalate", raw, status)
    assert result.returncode == 76 and not consumer.events(), result.stderr
    rows = q.list_markers()
    assert len(rows) == 1 and rows[0]["attempts"] == 0 and rows[0]["mode"] == "fast"
    assert (
        q.get_inflight(consumer.hash) is None
        and _history(consumer)[0]["typed_applied_state"] == "pending"
    )
    assert q.get_repo_state(consumer.hash)["last_full"] is None


@pytest.mark.parametrize("provider", ["cbm", "gitnexus"])
@pytest.mark.parametrize("mode", ["fast", "moderate", "full"])
@pytest.mark.parametrize("rc", ["0", "3", "75", "1"])
def test_provider_mode_result_matrix_preserves_debt_and_provider_clocks(
    consumer, provider, mode, rc
):
    q = consumer.queue
    q.write_marker(consumer.repo, provider, mode)
    q.stamp_full(consumer.hash)
    before = q.get_repo_state(consumer.hash)["last_full"]
    result = consumer.run(**{"TEST_" + provider.upper() + "_RC": rc})
    assert result.returncode == 0 and len(consumer.events()) == 1, result.stderr
    assert consumer.events()[0] == {"repo": consumer.repo, "provider": provider, "mode": mode}
    rows, state = q.list_markers(), q.get_repo_state(consumer.hash)
    if rc == "0":
        assert rows == []
        assert (state["last_full"] != before) == (provider == "cbm" and mode == "full")
    else:
        assert len(rows) == 1 and rows[0]["provider"] == provider and rows[0]["attempts"] == 1
        assert state["last_full"] == before
    assert state["full_backoff"] is None


@pytest.mark.parametrize("provider", ["cbm", "gitnexus"])
@pytest.mark.parametrize("mode", ["fast", "moderate", "full"])
@pytest.mark.parametrize("scenario", ["unstarted", "resource"])
def test_native_evidence_distinguishes_neutral_deferral_from_resource_hold(
    consumer, provider, mode, scenario
):
    q = consumer.queue
    q.write_marker(consumer.repo, provider, mode)
    q.stamp_full(consumer.hash)
    before = q.get_repo_state(consumer.hash)["last_full"]
    result = consumer.run(TEST_NATIVE_SCENARIO=scenario)
    assert result.returncode == 0, result.stderr
    row = _history(consumer)[0]
    resource = scenario == "resource"
    assert len(consumer.events()) == int(resource)
    assert row["typed_applied_state"] == "pending"
    assert row["typed_charged_attempts"] == int(resource)
    assert row["completion_kind"] == ("failure" if resource else "unstarted")
    assert row["safety_kind"] == ("resource" if resource else None)
    assert q.list_markers()[0]["attempts"] == int(resource)
    assert q.get_repo_state(consumer.hash)["last_full"] == before
    assert q.get_inflight(consumer.hash) is None
    if resource:
        # Neither a later tick nor a fresh generation grants another launch.
        q.write_marker(consumer.repo, provider, mode)
        assert consumer.run().returncode == 0 and len(consumer.events()) == 1
    else:
        assert consumer.run().returncode == 0 and len(consumer.events()) == 1
        assert _history(consumer)[1]["typed_applied_state"] == "consumed"


@pytest.mark.parametrize("mode", ["fast", "moderate"])
@pytest.mark.parametrize("rc", ["0", "1", "3", "75"])
def test_escalated_full_preserves_original_generation_and_backoff_rules(consumer, mode, rc):
    q = consumer.queue
    q.write_marker(consumer.repo, "cbm", mode)
    result = consumer.run(TEST_CBM_RC=rc)
    assert result.returncode == 0 and consumer.events()[0]["mode"] == "full", result.stderr
    rows, state = q.list_markers(), q.get_repo_state(consumer.hash)
    if rc == "0":
        assert rows == [] and state["last_full"] is not None
    else:
        assert len(rows) == 1 and rows[0]["mode"] == mode and rows[0]["attempts"] == 0
        assert state["last_full"] is None
    assert (state["full_backoff"] is not None) == (rc != "0")


@pytest.mark.parametrize(
    "extra",
    [
        {"CODE_INTEL_FAKE_LOADAVG": "3"},
        {"CODE_INTEL_FAKE_IOWAIT": "80"},
        {"CODE_INTEL_FAKE_CLAUDE_CPU": "95"},
    ],
)
def test_actual_consumer_idle_gate_defers_before_claim(consumer, extra):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    result = consumer.run(**extra)
    assert result.returncode == 0 and not consumer.events(), result.stderr
    assert _history(consumer) == [] and q.list_markers()[0]["attempts"] == 0


@pytest.mark.parametrize(
    ("cpu", "io", "memory", "launch"),
    [("0.00", "0.00", "0.00", True), ("20.50", "0.00", "0.00", False),
     ("0.00", "20.50", "0.00", False), ("0.00", "0.00", "20.50", False),
     ("0.00", None, "0.00", False)],
)
def test_captured_runner_uses_local_incus_pressure_before_claim(consumer, cpu, io, memory, launch):
    root = consumer.directory / "synthetic cgroup"
    root.mkdir()
    for name, value in (("cpu", cpu), ("io", io), ("memory", memory)):
        if value is not None:
            (root / f"{name}.pressure").write_text(
                f"some avg10={value} avg60=0.00 avg300=0.00 total=0\n"
                f"full avg10={value} avg60=0.00 avg300=0.00 total=0\n"
            )
    pressure = consumer.runner.parent / "lib/proc_pressure.sh"
    with pressure.open("a") as handle:
        handle.write("\npressure_source() { printf incus; }\n"
                     f"_pressure_cgroup_root() {{ printf %s {shlex.quote(str(root))}; }}\n")
    queue = consumer.queue
    queue.write_marker(consumer.repo, "gitnexus", "fast")
    result = consumer.run(CODE_INTEL_FAKE_LOADAVG="99", CODE_INTEL_FAKE_IOWAIT="99")
    assert result.returncode == 0, result.stderr
    assert bool(consumer.events()) is launch
    if not launch:
        assert _history(consumer) == [] and queue.list_markers()[0]["attempts"] == 0


@pytest.mark.parametrize("load,expected", [("3", 1), ("7", 0)])
def test_starved_actual_consumer_uses_relaxed_window(consumer, load, expected):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    with q._write_db() as db:
        db.execute("UPDATE pending SET requested_at=?", (q.time.time() - 86410,))
    result = consumer.run(CODE_INTEL_FAKE_LOADAVG=load, CODE_INTEL_FAKE_CLAUDE_CPU="95")
    assert result.returncode == 0 and len(consumer.events()) == expected, result.stderr
    assert len(q.list_markers()) == 1 - expected


@pytest.mark.parametrize("sentinel_form", ["absolute", "tilde", "relative-invalid"])
def test_disabled_cbm_preserves_generation_while_gitnexus_completes_once(consumer, sentinel_form):
    q = consumer.queue
    q.write_marker(consumer.repo, "both", "fast")
    q.stamp_full(consumer.hash)
    before = {k: v for k, v in q.list_markers()[0].items() if k != "age_s"}
    home = consumer.directory
    sentinel = home / "off"
    if sentinel_form == "absolute":
        configured_sentinel(home, str(sentinel))
    elif sentinel_form == "tilde":
        configured_sentinel(home, "~/off")
    else:
        configured_sentinel(home, "relative-off")
    sentinel.touch()
    for _ in range(3):
        result = consumer.run()
        assert result.returncode == 0, result.stderr
    rows = q.list_markers()
    assert len(rows) == 1 and {k: v for k, v in rows[0].items() if k != "age_s"} == before
    assert [event["provider"] for event in consumer.events()] == ["gitnexus"]
    assert len(_history(consumer)) == 1 and _history(consumer)[0]["provider"] == "gitnexus"
    log = (consumer.directory / ".genesis/code-intelligence-runner.log").read_text()
    assert "CBM unavailable — leaving request pending (reason above)" in log and "CBM disabled" not in log


def test_disablement_after_idle_before_claim_restores_exact_generation(consumer):
    q = consumer.queue
    q.write_marker(consumer.repo, "cbm", "fast")
    sentinel = consumer.directory / ".genesis/codebase-memory-mcp.disabled"
    result = consumer.run(TEST_DISABLE_BEFORE_CLAIM=str(sentinel))
    assert result.returncode == 0 and sentinel.exists() and not consumer.events(), result.stderr
    rows = q.list_markers()
    assert len(rows) == 1 and rows[0]["mode"] == "fast" and rows[0]["attempts"] == 0
    history = _history(consumer)
    assert (
        len(history) == 1
        and history[0]["typed_applied_state"] == "pending"
        and history[0]["typed_charged_attempts"] == 0
    )
    log = (consumer.directory / ".genesis/code-intelligence-runner.log").read_text()
    assert "CBM unavailable after claim — restored request (reason above)" in log


def test_claim_uses_new_mode_without_widening_to_new_sibling(consumer):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    result = consumer.run(TEST_WRITE_BEFORE_CLAIM="both")
    assert result.returncode == 0, result.stderr
    assert consumer.events() == [{"repo": consumer.repo, "provider": "gitnexus", "mode": "full"}]
    rows = q.list_markers()
    assert len(rows) == 1 and rows[0]["provider"] == "cbm" and rows[0]["mode"] == "full"
    assert q.get_repo_state(consumer.hash)["last_full"] is None


@pytest.mark.parametrize("new_generation", [False, True])
def test_cap_retirement_preserves_a_new_same_provider_generation(consumer, new_generation):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    for attempt in range(1, q.MAX_ATTEMPTS + 1):
        extra = {"TEST_GITNEXUS_RC": "1"}
        if new_generation and attempt == q.MAX_ATTEMPTS:
            extra["TEST_ENQUEUE_AT"] = str(q.MAX_ATTEMPTS)
        result = consumer.run(**extra)
        assert result.returncode == 0, result.stderr
    assert len(consumer.events()) == q.MAX_ATTEMPTS
    rows = q.list_markers()
    assert len(rows) == int(new_generation)
    if new_generation:
        assert rows[0]["provider"] == "gitnexus" and rows[0]["attempts"] == 0
    assert q.get_failed(consumer.hash, provider="gitnexus")["attempts"] == q.MAX_ATTEMPTS
    assert [row["typed_charged_attempts"] for row in _history(consumer)] == list(
        range(1, q.MAX_ATTEMPTS + 1)
    )


@pytest.mark.parametrize("remembered", [False, True])
def test_reconciliation_restores_unstarted_or_settles_retained_success(consumer, remembered):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    context = q.claim(consumer.hash, provider="gitnexus")["context"]
    if remembered:
        q.remember_outcome(context, "consume")
    result = consumer.run()
    assert result.returncode == 0 and not consumer.events(), result.stderr
    history = _history(consumer)
    assert q.get_inflight(consumer.hash) is None
    assert [row["scalar_action"] for row in history] == (["consume"] if remembered else ["restore"])
    assert all(row["charged_attempts"] == 0 for row in history)
    assert len(q.list_markers()) == int(not remembered)
    if not remembered:
        assert consumer.run().returncode == 0 and not consumer.events()
        assert _history(consumer)[0]["safety_kind"] == "uncertainty"


def test_native_unreserved_claim_restores_then_sends_once(consumer):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    claimed = q.claim_native(consumer.hash, provider="gitnexus")
    assert claimed["context"]["protocol"] == 3
    result = consumer.run()
    assert result.returncode == 0 and len(consumer.events()) == 1, result.stderr
    assert q.list_markers() == [] and q.get_inflight(consumer.hash) is None
    history = _history(consumer)
    assert [row["typed_applied_state"] for row in history] == ["pending", "consumed"]
    assert [row["typed_charged_attempts"] for row in history] == [0, 0]
    assert consumer.run().returncode == 0 and len(consumer.events()) == 1


def test_runner_reconciles_ended_owner_before_claiming_and_respects_repo_lock(consumer):
    q = consumer.queue
    q.write_marker(consumer.repo, "both", "fast")
    claimed = q.claim_native(consumer.hash, provider="cbm")
    reserve_dead_owner(q, q._proof, claimed)
    lock_dir = consumer.directory / ".genesis/locks"
    lock_dir.mkdir(exist_ok=True)
    with (lock_dir / f"code-intel-{consumer.hash}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        blocked = consumer.run()
        assert blocked.returncode == 0, blocked.stderr
        assert "queue busy at owner-loss reconciliation" in (
            consumer.directory / ".genesis/code-intelligence-runner.log"
        ).read_text()
        assert not consumer.events()
        assert q.execution_status(claimed["context"])["control_closure"] is None

    recovered = consumer.run()
    assert recovered.returncode == 0, recovered.stderr
    closed = q.execution_status(claimed["context"])
    assert closed["control_closure"]["data"]["state"] == "orphaned"
    assert closed["typed_charged_attempts"] == 0 and closed["safety_kind"] == "uncertainty"
    assert consumer.events() == [{"repo": consumer.repo, "provider": "gitnexus", "mode": "fast"}]
    assert consumer.run().returncode == 0
    assert q.execution_status(claimed["context"]) == closed
    assert len(consumer.events()) == 1


def test_legacy_possible_native_claim_is_not_reconciled_or_dispatched(consumer):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    path = q.marker_dir() / (consumer.hash + ".inflight.json")
    path.write_text(
        json.dumps(
            dict(
                repo_path=consumer.repo,
                tools="both",
                mode="fast",
                requested_at=1,
                attempts=4,
                claim_id="old",
            )
        )
    )
    q.list_markers()
    before = q.get_inflight(consumer.hash)
    result = consumer.run()
    assert result.returncode == 0 and not consumer.events(), result.stderr
    assert q.get_inflight(consumer.hash) == before and before["protocol"] == 1
    assert len(q.list_markers()) == 1 and len(_history(consumer)) == 1


@pytest.mark.parametrize("status,raw", [(0, b"unknown\n"), (0, b""), (1, b"")])
def test_applied_success_with_lost_or_invalid_answer_is_never_resent(consumer, status, raw):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    result = _fault(consumer, "native-outcome", raw, status, after=True)
    assert result.returncode == 76 and len(consumer.events()) == 1, result.stderr
    assert (
        q.get_inflight(consumer.hash) is None
        and _history(consumer)[0]["typed_applied_state"] == "consumed"
    )
    assert consumer.run().returncode == 0 and len(consumer.events()) == 1
    assert len(_history(consumer)) == 1


def _wait_file(path, *, process=None):
    deadline = time.monotonic() + 15
    while not path.exists():
        if process is not None and process.poll() is not None:
            pytest.fail(f"owned locker exited before readiness: {process.returncode}")
        assert time.monotonic() < deadline, "owned deterministic fixture did not reach its barrier"
        time.sleep(0.01)


def test_real_busy_completion_spools_then_next_tick_settles_without_resend(consumer):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    started = consumer.directory / "provider.started"
    allow = consumer.directory / "provider.allow"
    ready = consumer.directory / "locker.ready"
    release = consumer.directory / "locker.release"
    done = consumer.directory / "locker.done"
    assert not any(path.exists() for path in (started, allow, ready, release, done))
    script = consumer.directory / "owned_locker.py"
    script.write_text(
        "import sqlite3,sys,time\nfrom pathlib import Path\n"
        "db=sqlite3.connect(sys.argv[1],isolation_level=None)\n"
        "try:\n"
        "    db.execute('BEGIN IMMEDIATE')\n"
        "    Path(sys.argv[2]).write_text('write reservation acquired')\n"
        "    deadline=time.monotonic()+20\n"
        "    while not Path(sys.argv[3]).exists():\n"
        "        if time.monotonic()>deadline: raise RuntimeError('owned locker barrier expired')\n"
        "        time.sleep(.01)\n"
        "    db.rollback()\n"
        "finally: db.close()\n"
        "Path(sys.argv[4]).write_text('normal release')\n"
    )
    locker = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        tick = pool.submit(
            consumer.run, TEST_PROVIDER_READY=str(started), TEST_PROVIDER_ALLOW=str(allow),
            TEST_SHORT_OUTCOME_WAIT="1",
        )
        try:
            _wait_file(started)
            locker = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    str(script),
                    str(q.database_path()),
                    str(ready),
                    str(release),
                    str(done),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            _wait_file(ready, process=locker)
            allow.write_text("provider may finish after write reservation")
            result = tick.result(timeout=20)
            assert result.returncode == 76 and len(consumer.events()) == 1, result.stderr
            spools = list(q.marker_dir().glob(".execution-spool-*.spool"))
            assert len(spools) == 3 and locker.poll() is None
            events = [json.loads(path.read_bytes()) for path in spools]
            assert {event["kind"] for event in events} == {"terminal", "cleanup", "control-closure"}
            assert all(
                event["version"] == 3
                and event["context"]["hash"] == consumer.hash
                and event["context"]["provider"] == "gitnexus"
                for event in events
            )
            release.write_text("ordinary test-owner release")
            assert locker.wait(timeout=10) == 0 and done.read_text() == "normal release"
        finally:
            allow.touch()
            release.touch()
            if locker is not None:
                locker.wait(timeout=10)
        assert tick.done()
    result = consumer.run()
    assert result.returncode == 0 and len(consumer.events()) == 1, result.stderr
    assert q.list_markers() == [] and q.get_inflight(consumer.hash) is None
    assert not list(q.marker_dir().glob(".execution-spool-*"))
    history = _history(consumer)
    assert (
        len(history) == 1
        and history[0]["typed_applied_state"] == "consumed"
        and history[0]["typed_charged_attempts"] == 0
    )


def test_transport_creation_failure_preserves_work_before_reconciliation(consumer):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    binpath = consumer.directory / "fault-bin"
    binpath.mkdir()
    tool = binpath / "mktemp"
    tool.write_text("#!/usr/bin/env bash\nexit 1\n")
    tool.chmod(0o700)
    result = consumer.run(PATH=str(binpath) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"))
    assert result.returncode == 76 and not consumer.events(), result.stderr
    assert len(q.list_markers()) == 1 and _history(consumer) == []


@pytest.mark.parametrize("status", [1, 2, 143])
def test_committed_claim_error_status_cannot_authorize_valid_looking_output(consumer, status):
    q = consumer.queue
    q.write_marker(consumer.repo, "gitnexus", "fast")
    raw = _wire("1", "claim", consumer.hash, consumer.repo, "gitnexus", "fast", "opaque")
    result = _fault(consumer, "claim-native", raw, status, after=True)
    assert result.returncode == 76 and not consumer.events(), result.stderr
    assert q.get_inflight(consumer.hash)["protocol"] == 3
    assert len(_history(consumer)) == 1 and _history(consumer)[0]["scalar_action"] is None
    assert _history(consumer)[0]["typed_applied_state"] is None


@pytest.mark.parametrize("command", ["list-legs", "claim-native", "should-escalate"])
def test_actual_machine_child_signal_is_an_observation_error(consumer, command):
    q = consumer.queue
    q.write_marker(consumer.repo, "cbm", "fast")
    proxy = consumer.runner.parent / "lib/index_marker.py"
    original = proxy.read_text()
    needle = "    command = args[0]\n"
    assert original.count(needle) == 1
    proxy.write_text(
        original.replace(
            needle,
            needle
            + f"    if command=={command!r}:\n        import signal\n        os.kill(os.getpid(),signal.SIGTERM)\n",
        )
    )
    result = consumer.run()
    assert result.returncode == 76 and not consumer.events(), result.stderr
    rows = q.list_markers()
    assert len(rows) == 1 and rows[0]["attempts"] == 0
    history = _history(consumer)
    assert len(history) == (1 if command == "should-escalate" else 0)
    if history:
        assert (
            history[0]["typed_applied_state"] == "pending" and q.get_inflight(consumer.hash) is None
        )
