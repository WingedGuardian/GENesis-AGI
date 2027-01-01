"""An executor step's status uses the session's own final report (cc/final_status.py).

A step denied what it needed usually exits cleanly and claims nothing, so
``parse_step_output`` defaulted it to completed. Now a reported ``blocked`` or
``failed`` wins over that default as ``blocked``; the engine's existing
blocker notification then reaches the owner. A self-report never makes a step
``failed`` (owner ruling): failed starts automatic re-runs of a step that may
already have done its work.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from genesis.autonomy.executor.step_dispatcher import StepDispatcher, _block_kind, _step_status
from genesis.cc.final_status import FinalStatus
from genesis.cc.types import CCOutput


def _out(text: str = "did the thing", report=None) -> CCOutput:
    return CCOutput(
        session_id="cc-1",
        text=text,
        model_used="sonnet",
        cost_usd=0.0,
        input_tokens=1,
        output_tokens=1,
        duration_ms=10,
        exit_code=0,
        final_status=report,
    )


DENIED = FinalStatus("blocked", "secrets.env denied")


@pytest.mark.parametrize(
    ("parsed", "report", "expected"),
    [
        # No JSON at all: a reported stop is a block, and its reason is the result.
        ({}, DENIED, ("blocked", "secrets.env denied", "secrets.env denied")),
        ({}, FinalStatus("failed", "tests fail"), ("blocked", "tests fail", "tests fail")),
        ({}, FinalStatus("blocked"), ("blocked", "Step reported blocked", "Step reported blocked")),
        # Nothing to stop on: the old default, untouched.
        ({}, FinalStatus("completed", "done"), ("completed", None, None)),
        ({}, None, ("completed", None, None)),
        ({}, FinalStatus("malformed"), ("completed", None, None)),
        # An explicit JSON "completed": a reported stop wins, always as a block.
        ({"status": "completed"}, DENIED, ("blocked", "secrets.env denied", "secrets.env denied")),
        ({"status": "completed"}, FinalStatus("failed", "x"), ("blocked", "x", "x")),
        # The step's own result text is kept when it gave one.
        ({"status": "completed", "result": "r"}, DENIED, ("blocked", "secrets.env denied", None)),
        # Any other JSON status stands, with its own blocker text.
        (
            {"status": "blocked", "blocker_description": "own words"},
            FinalStatus("failed", "x"),
            ("blocked", "own words", None),
        ),
        # A JSON failure is a self-report too: it blocks, never auto-recovers.
        ({"status": "failed"}, None, ("blocked", "Step reported failed", "Step reported failed")),
        (
            {"status": "failed", "blocker_description": "tests fail"},
            None,
            ("blocked", "tests fail", "tests fail"),
        ),
        (
            {"status": "failed"},
            FinalStatus("failed", "session failed"),
            ("blocked", "session failed", "session failed"),
        ),
        (
            {"status": "failed", "blocker_description": "step reason"},
            FinalStatus("failed", "session failed"),
            ("blocked", "step reason", "step reason"),
        ),
        ({"status": "failed"}, FinalStatus("blocked"), ("blocked", "Step reported failed", "Step reported failed")),
        ({"status": "failed"}, FinalStatus("malformed"), ("blocked", "Step reported failed", "Step reported failed")),
        (
            {"status": "failed", "result": "partial"},
            FinalStatus("completed"),
            ("blocked", "Step reported failed", None),
        ),
        # A final report that says completed never explains a JSON failure.
        (
            {"status": "failed"},
            FinalStatus("completed", "all tests pass"),
            ("blocked", "Step reported failed", "Step reported failed"),
        ),
    ],
)
def test_the_step_status_table(parsed, report, expected):
    assert _step_status(parsed, _out(report=report)) == expected


def test_an_output_without_the_field_keeps_the_old_default():
    class Legacy:
        text = "x"

    assert _step_status({}, Legacy()) == ("completed", None, None)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        # An object reason on a reported failure: a block with its text, not a crash.
        (
            {"status": "failed", "blocker_description": {"reason": "need access"}},
            ("blocked", '{"reason": "need access"}', '{"reason": "need access"}'),
        ),
        # A null or non-string result never reaches the engine as anything but text.
        ({"status": "completed", "result": None}, ("completed", None, "")),
        ({"status": "completed", "result": {"done": 1}}, ("completed", None, '{"done": 1}')),
        ({"status": "blocked", "result": 3, "blocker_description": 7}, ("blocked", "7", "3")),
    ],
)
async def test_a_step_field_of_any_type_reaches_the_engine_as_text(monkeypatch, payload, expected):
    monkeypatch.setattr("genesis.db.crud.task_steps.update_step", AsyncMock())
    invoker = AsyncMock()
    invoker.run = AsyncMock(return_value=_out(text=json.dumps(payload)))
    sd = StepDispatcher(db=AsyncMock(), invoker=invoker, autonomous_dispatcher=None)
    step = {"idx": 0, "type": "code", "description": "test step"}
    # execute_step slices the result outside its own error handling.
    result = await sd.execute_step("t-1", step, [])
    assert (result.status, result.blocker_description, result.result) == expected


async def test_a_step_asks_for_a_report_and_a_reported_block_surfaces():
    invoker = AsyncMock()
    invoker.run = AsyncMock(
        return_value=_out(text=json.dumps({"result": "partial"}), report=DENIED)
    )
    sd = StepDispatcher(db=AsyncMock(), invoker=invoker, autonomous_dispatcher=None)
    step = {"idx": 0, "type": "code", "description": "test step"}
    result = await sd.dispatch_step("t-1", step, [])
    assert invoker.run.await_args.args[0].report_status is True
    assert (result.status, result.blocker_description, result.result) == (
        "blocked",
        "secrets.env denied",
        "partial",
    )


@pytest.mark.parametrize(
    ("parsed", "report", "kind"),
    [
        # A reported failure that decided the block: Cancel only (owner ruling).
        ({}, FinalStatus("failed", "tests fail"), "step_failed"),
        ({"status": "completed"}, FinalStatus("failed"), "step_failed"),
        # The step's own JSON failed is a reported failure too.
        ({"status": "failed"}, FinalStatus("failed"), "step_failed"),
        ({"status": "failed"}, None, "step_failed"),
        # A reported block is a question (Retry + Cancel).
        ({}, DENIED, None),
        # The step's own JSON blocked decided it: a question.
        ({"status": "blocked"}, FinalStatus("failed", "x"), None),
        ({}, None, None),
        ({}, FinalStatus("malformed"), None),
        ({}, FinalStatus("completed", "done"), None),
    ],
)
def test_the_block_kind_table(parsed, report, kind):
    assert _block_kind(parsed, _out(report=report)) == kind


async def test_a_reported_failure_blocks_with_the_step_failed_kind():
    invoker = AsyncMock()
    invoker.run = AsyncMock(return_value=_out(report=FinalStatus("failed", "tests fail")))
    sd = StepDispatcher(db=AsyncMock(), invoker=invoker, autonomous_dispatcher=None)
    result = await sd.dispatch_step("t-1", {"idx": 0, "type": "code", "description": "s"}, [])
    assert (result.status, result.block_kind) == ("blocked", "step_failed")
