"""Contract: the container's held-question report reads the host status the
Guardian really writes (#5826).

The report's own tests feed a hand-built status dict. Here the hold is written
by the Guardian's own gate and Deny code, saved with the state machine's own
writer, and read back as JSON, which is what the gateway's ``status`` verb
returns. A field the serializer drops or renames leaves the report silent, and
this test fails.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from genesis.guardian import check, gate_record
from genesis.guardian.config import GuardianConfig
from genesis.guardian.held_report import HeldReporter
from genesis.guardian.state_machine import ConfirmationStateMachine, StateData
from tests.test_guardian._gate_driver import FakeGateChannel

_FAILING = ["health_api", "heartbeat"]


def _ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat()


async def _host_status(tmp_path: Path, *, deny: bool, monkeypatch) -> dict:
    """A host hold written by the Guardian's code, as the gateway returns it."""
    sm = ConfirmationStateMachine(GuardianConfig())
    sm._state = StateData.from_dict(
        {
            "current_state": "confirmed_dead",
            "first_failure_at": _ago(8),
        }
    )
    channel = FakeGateChannel(sm)
    # The question went out seven hours ago.
    monkeypatch.setattr(check, "_now_iso", lambda: _ago(7))
    await check._open_gate(
        sm,
        channel,
        AsyncMock(),
        stage="gate1",
        text="Approve recovery?",
        failing=_FAILING,
    )
    if deny:
        snapshot = SimpleNamespace(failed_signals=[SimpleNamespace(name=n) for n in _FAILING])
        await check._deny_gate(sm, channel, gate_record.Decision(keyword="DENY"), snapshot)
    path = tmp_path / "state.json"
    assert sm.save_state(path)
    return json.loads(path.read_text())


@pytest.mark.parametrize("deny", [False, True], ids=["open-question", "owner-deny"])
async def test_the_report_fires_on_the_status_the_guardian_writes(
    tmp_path: Path,
    monkeypatch,
    deny: bool,
):
    status = await _host_status(tmp_path, deny=deny, monkeypatch=monkeypatch)
    remote = SimpleNamespace(status=AsyncMock(return_value=status))
    alert = AsyncMock(return_value=True)
    reporter = HeldReporter(remote, alert, lambda: None)

    await reporter.check()

    alert.assert_awaited_once()
    kwargs = alert.await_args.kwargs
    assert ("Deny held" if deny else "question held") in kwargs["topic"]
    # The question is timed from its send (7 h ago), the Deny from the outage
    # start (8 h ago), so a dropped sent_at reads as the wrong age.
    assert ("for 8 h" if deny else "for 7 h") in kwargs["context"]
    kind = "deny" if deny else "question"
    assert kwargs["source_id"] == f"guardian:held_{kind}:{status['first_failure_at']}"
    for name in _FAILING:
        assert name in kwargs["context"]
